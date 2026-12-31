import inspect
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.core import carrier_routing, number_offers
from hailhq.core.carrier_offer import CarrierOffer
from hailhq.core.carrier_routing import CARRIERS, DIDWW, TELNYX, TWILIO, carrier
from hailhq.core.config import settings
from hailhq.core.models import PhoneNumber, SipConnection
from hailhq.core.providers.voice import CarrierNotConfigured


@pytest.fixture(autouse=True)
def trunks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_twilio")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    monkeypatch.setattr(settings, "telnyx_sip_username", "hail-sip")
    monkeypatch.setattr(settings, "livekit_didww_sip_outbound_trunk_id", "ST_didww")


def test_each_carrier_uses_its_own_trunk() -> None:
    assert carrier("twilio").voice_route() == ("ST_twilio", {})
    assert carrier("telnyx").voice_route() == (
        "ST_telnyx",
        {"X-Telnyx-Username": "hail-sip"},
    )
    assert carrier("didww").voice_route() == ("ST_didww", {})


@pytest.mark.parametrize(
    ("provider", "setting"),
    [
        ("twilio", "livekit_twilio_sip_outbound_trunk_id"),
        ("telnyx", "livekit_telnyx_sip_outbound_trunk_id"),
        ("telnyx", "telnyx_sip_username"),
        ("didww", "livekit_didww_sip_outbound_trunk_id"),
    ],
)
def test_missing_trunk_is_an_error(
    monkeypatch: pytest.MonkeyPatch, provider: str, setting: str
) -> None:
    monkeypatch.setattr(settings, setting, "")
    with pytest.raises(ValueError, match=setting.upper()):
        carrier(provider).voice_route()


def test_unknown_carrier_is_an_error() -> None:
    with pytest.raises(ValueError, match="Unsupported"):
        carrier("vonage").voice_route()


def test_didww_sells_no_sms_through_hail() -> None:
    with pytest.raises(ValueError, match="cannot send SMS"):
        carrier_routing.sms_route("didww")
    with pytest.raises(ValueError, match="cannot send SMS"):
        carrier_routing.sms_status_path("didww")
    assert carrier_routing.sms_status_path("twilio") == "sms/status"
    assert carrier_routing.sms_status_path("telnyx") == "sms/telnyx"


def test_inbound_trunk_is_shared_unless_overridden(monkeypatch) -> None:
    # config.py folds LIVEKIT_SIP_INBOUND_TRUNK_ID into the per-carrier
    # attributes at load time; the registry reads the folded values.
    for name in ("twilio", "telnyx", "didww"):
        monkeypatch.setattr(settings, f"livekit_{name}_sip_inbound_trunk_id", "ST_in")
    assert carrier("twilio").inbound_trunk() == "ST_in"
    assert carrier("telnyx").inbound_trunk() == "ST_in"
    assert carrier("didww").inbound_trunk() == "ST_in"
    monkeypatch.setattr(settings, "livekit_didww_sip_inbound_trunk_id", "ST_in_dw")
    assert carrier("didww").inbound_trunk() == "ST_in_dw"


def test_missing_inbound_trunk_names_the_shared_key(monkeypatch) -> None:
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "")
    with pytest.raises(ValueError, match="LIVEKIT_SIP_INBOUND_TRUNK_ID"):
        carrier("twilio").inbound_trunk()


def test_every_carrier_has_inbound_hooks() -> None:
    for entry in carrier_routing.CARRIERS.values():
        assert callable(entry.inbound_trunk)
        assert callable(entry.attach_inbound)
        assert callable(entry.detach_inbound)


def test_pending_timeout_per_carrier() -> None:
    assert carrier(TWILIO).pending_timeout == timedelta(hours=2)
    assert carrier(TELNYX).pending_timeout == timedelta(days=7)
    assert carrier(DIDWW).pending_timeout == timedelta(days=7)


def test_poll_interval_per_carrier() -> None:
    assert carrier(TWILIO).poll_interval == timedelta(minutes=1)
    assert carrier(TELNYX).poll_interval == timedelta(minutes=1)
    assert carrier(DIDWW).poll_interval == timedelta(minutes=1)
    assert carrier(DIDWW).slow_poll_interval == timedelta(minutes=15)
    assert carrier(TWILIO).slow_poll_interval is None
    assert carrier(TELNYX).slow_poll_interval == timedelta(minutes=15)


def test_didww_purchase_completes_later() -> None:
    assert carrier(DIDWW).async_orders is True


# -- one interface for every carrier ---------------------------------------

VOICE = "hailhq.core.providers.voice"


def _offer(provider: str) -> CarrierOffer:
    return CarrierOffer(
        provider=provider,
        e164="+351300000001",
        country_code="PT",
        number_type="national",
        capabilities=["voice"],
        monthly_cents=350,
        setup_cents=350,
        readiness="ready",
        verification_id="ver-1",
        address_id="addr-1",
    )


@pytest.mark.parametrize("name", list(CARRIERS))
def test_every_carrier_has_the_whole_interface(name: str) -> None:
    entry = carrier(name)
    for fn in (
        entry.offers,
        entry.stock,
        entry.place_order,
        entry.order_outcome,
        entry.release,
    ):
        assert inspect.iscoroutinefunction(fn)


def test_every_listed_carrier_is_asked_for_offers() -> None:
    assert number_offers.PROVIDERS == tuple(CARRIERS)
    assert tuple(CARRIERS) == ("twilio", "telnyx", "didww")


@pytest.mark.parametrize(
    ("name", "inner", "args"),
    [
        (TWILIO, "twilio.twilio_offers", {}),
        (TELNYX, "telnyx.telnyx_offers", {}),
        (DIDWW, "didww.didww_offers", {}),
    ],
)
async def test_offers_reach_the_carrier(monkeypatch, name, inner, args) -> None:
    found = AsyncMock(return_value=[_offer(name)])
    monkeypatch.setattr(f"{VOICE}.{inner}", found)
    org = uuid4()
    offers = await carrier(name).offers(
        org, "PT", "national", ["voice"], "+351300000001"
    )
    assert offers == [_offer(name)]
    assert found.await_args.args[:4] == (org, "PT", "national", ["voice"])
    assert found.await_args.kwargs["e164"] == "+351300000001"
    await carrier(name).offers(org, "US", "local", ["voice"], None, "480")
    assert found.await_args.kwargs["area_code"] == "480"
    await carrier(name).offers(
        org, "US", "local", ["voice"], None, None, "Phoenix", "AZ"
    )
    assert found.await_args.kwargs["city"] == "Phoenix"
    assert found.await_args.kwargs["region"] == "AZ"


@pytest.mark.parametrize("name", list(CARRIERS))
async def test_stock_reaches_the_carrier(monkeypatch, name) -> None:
    found = AsyncMock(return_value=["AZ", None])
    monkeypatch.setattr(f"{VOICE}.{name}.{name}_stock", found)
    regions = await carrier(name).stock("US", "local", ["voice"], "Phoenix", "AZ", 5)
    assert regions == ["AZ", None]
    # Telnyx also gets its shared HTTP client.
    assert found.await_args.args[:3] == ("US", "local", ["voice"])
    assert found.await_args.kwargs == {"city": "Phoenix", "region": "AZ", "count": 5}


async def test_place_order_reaches_each_carrier(monkeypatch) -> None:
    number_id = uuid4()
    twilio = AsyncMock(return_value="PN1")
    telnyx = AsyncMock(return_value="order-t")
    didww = AsyncMock(return_value="order-d")
    monkeypatch.setattr(f"{VOICE}.twilio.purchase_ordered_number", twilio)
    monkeypatch.setattr(f"{VOICE}.telnyx.place_number_order", telnyx)
    monkeypatch.setattr(f"{VOICE}.didww.place_didww_order", didww)
    assert await carrier(TWILIO).place_order(number_id, _offer(TWILIO)) == "PN1"
    assert await carrier(TELNYX).place_order(number_id, _offer(TELNYX)) == "order-t"
    assert await carrier(DIDWW).place_order(number_id, _offer(DIDWW)) == "order-d"
    twilio.assert_awaited_once_with("+351300000001", number_id, "ver-1", "addr-1")
    telnyx.assert_awaited_once_with(number_id, "+351300000001", "ver-1", ["voice"])
    didww.assert_awaited_once_with(number_id, "+351300000001", "addr-1")


async def test_order_outcome_reaches_each_carrier(monkeypatch) -> None:
    number_id = uuid4()
    telnyx = AsyncMock(return_value=("pending", None, "order-t"))
    didww = AsyncMock(return_value=("pending", "did-1", "order-d"))
    monkeypatch.setattr(f"{VOICE}.telnyx.telnyx_order_outcome", telnyx)
    monkeypatch.setattr(f"{VOICE}.didww.didww_order_outcome", didww)
    e164 = "+351300000001"
    assert await carrier(TELNYX).order_outcome(
        e164, number_id, "order-t", _offer(TELNYX)
    ) == ("pending", None, "order-t")
    assert await carrier(DIDWW).order_outcome(
        e164, number_id, "order-d", _offer(DIDWW)
    ) == ("pending", "did-1", "order-d")
    telnyx.assert_awaited_once_with(e164, number_id, "order-t")
    didww.assert_awaited_once_with(e164, number_id, "order-d", "addr-1")


@pytest.mark.parametrize(
    ("sid", "outcome"),
    [("PN1", ("active", "PN1", None)), (None, ("missing", None, None))],
)
async def test_twilio_order_outcome(monkeypatch, sid, outcome) -> None:
    number_id = uuid4()
    find = AsyncMock(return_value=sid)
    monkeypatch.setattr(f"{VOICE}.twilio.find_ordered_number", find)
    assert (
        await carrier(TWILIO).order_outcome(
            "+351300000001", number_id, None, _offer(TWILIO)
        )
        == outcome
    )
    find.assert_awaited_once_with("+351300000001", number_id)


async def test_release_reaches_each_carrier(monkeypatch) -> None:
    for name, inner in (
        (TWILIO, "twilio.release_twilio_number"),
        (TELNYX, "telnyx.release_telnyx_number"),
        (DIDWW, "didww.release_didww_number"),
    ):
        release = AsyncMock()
        monkeypatch.setattr(f"{VOICE}.{inner}", release)
        await carrier(name).release("res-1")
        release.assert_awaited_once_with("res-1")


async def test_twilio_release_without_credentials(monkeypatch) -> None:
    monkeypatch.setattr(settings, "twilio_account_sid", "")
    monkeypatch.setattr(settings, "twilio_auth_token", "")
    with pytest.raises(CarrierNotConfigured):
        await carrier(TWILIO).release("PN1")


async def test_only_didww_takes_a_registration_back(monkeypatch) -> None:
    assert carrier(TWILIO).revoke_registration is None
    assert carrier(TELNYX).revoke_registration is None
    revoke = AsyncMock(return_value="Document is blurry")
    monkeypatch.setattr(f"{VOICE}.didww.revoke_registration", revoke)
    org = uuid4()
    assert await carrier(DIDWW).revoke_registration(_offer(DIDWW), org) == (
        "Document is blurry"
    )
    revoke.assert_awaited_once_with("addr-1", org, "PT", "national")


def test_first_listed_carrier_wins_a_tie() -> None:
    ranked = number_offers.rank_offers([_offer(DIDWW), _offer(TELNYX), _offer(TWILIO)])
    assert ranked[0].provider == "twilio"


def test_each_sms_carrier_builds_its_own_client(monkeypatch) -> None:
    from hailhq.core.providers.sms.telnyx import TelnyxSmsProvider
    from hailhq.core.providers.sms.twilio import LazyTwilioSmsProvider

    monkeypatch.setattr(settings, "telnyx_api_key", "key")
    monkeypatch.setattr(settings, "telnyx_public_key", "public")
    twilio_sms = carrier_routing.sms_route(TWILIO)
    assert isinstance(twilio_sms, LazyTwilioSmsProvider)
    # One Twilio client per process.
    assert carrier_routing.sms_route(TWILIO) is twilio_sms
    assert isinstance(carrier_routing.sms_route(TELNYX), TelnyxSmsProvider)


def _http(status: int) -> Exception:
    from hailhq.core.providers.voice.base import CarrierRequestError

    return CarrierRequestError(status)


def _wrapped(cause: Exception) -> Exception:
    """A plug-in error raised from ``cause``."""
    try:
        try:
            raise cause
        except Exception as exc:
            raise RuntimeError("plug-in") from exc
    except RuntimeError as outer:
        return outer


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (_http(404), "gone"),
        (_http(410), "gone"),
        (_http(500), "outage"),
        (_http(503), "outage"),
        (_http(401), "outage"),
        (_http(408), "outage"),
        (_http(425), "outage"),
        (_http(429), "outage"),
        (_http(403), "refused"),
        (_http(409), "refused"),
        (_http(400), "final"),
        (_http(422), "final"),
        (_wrapped(_http(409)), "refused"),
        (TimeoutError(), "outage"),
        (ConnectionResetError(), "outage"),
        (_wrapped(TimeoutError()), "outage"),
        (CarrierNotConfigured("x"), "outage"),
    ],
)
def test_failure_kind(error, kind) -> None:
    assert carrier_routing.failure_kind(error) == kind


def test_failure_kind_network_errors_of_each_carrier_sdk() -> None:
    import httpx
    import requests

    request = httpx.Request("DELETE", "https://example.test")
    for error in (
        httpx.ConnectError("x", request=request),
        httpx.ReadTimeout("x", request=request),
        httpx.RemoteProtocolError("x", request=request),
        httpx.DecodingError("x", request=request),
        requests.ConnectionError("x"),
        requests.Timeout("x"),
        # A response cut off or garbled in transit: a blip, not a refusal.
        requests.exceptions.ChunkedEncodingError("x"),
        requests.exceptions.ContentDecodingError("x"),
        requests.exceptions.RetryError("x"),
    ):
        assert carrier_routing.failure_kind(error, unknown="refused") == "outage"


def test_failure_kind_reads_the_nearest_error_first() -> None:
    """A lost connection while handling a 403 (its ``__context__``) is an
    outage, bare or wrapped by a plug-in; a 403 raised while handling a
    lost connection is a refusal."""
    import httpx

    request = httpx.Request("DELETE", "https://example.test")

    def raised_during(error: Exception, handling: Exception) -> Exception:
        try:
            try:
                raise handling
            except Exception:
                raise error
        except Exception as exc:
            return exc

    connect = raised_during(httpx.ConnectError("x", request=request), _http(403))
    assert connect.__context__ is not None
    assert carrier_routing.failure_kind(connect, unknown="refused") == "outage"
    assert carrier_routing.failure_kind(_wrapped(connect), unknown="refused") == (
        "outage"
    )
    refused = raised_during(_http(403), httpx.ConnectError("x", request=request))
    assert carrier_routing.failure_kind(refused) == "refused"


def test_failure_kind_ignores_a_context_hidden_by_from_none() -> None:
    """``raise ... from None`` hides the error it was raised while handling:
    a lost connection there does not make a final error an outage."""
    import httpx

    request = httpx.Request("DELETE", "https://example.test")
    try:
        try:
            raise httpx.ConnectError("x", request=request)
        except httpx.ConnectError:
            raise KeyError("final") from None
    except KeyError as exc:
        hidden = exc
    assert hidden.__context__ is not None
    assert carrier_routing.failure_kind(hidden, unknown="refused") == "refused"


def test_failure_kind_of_an_error_with_no_carrier_answer() -> None:
    """A bug (KeyError) is ``unknown``: a discard step counts it refused,
    other callers retry it."""
    assert carrier_routing.failure_kind(KeyError("x")) == "outage"
    assert carrier_routing.failure_kind(KeyError("x"), unknown="refused") == "refused"


def test_escaped_discard_error() -> None:
    """An error a discard raised outside its steps, as discard raises it."""
    from hailhq.core.providers.verification.base import (
        DiscardRefused,
        VerificationProviderError,
        escaped_discard_error,
    )

    assert escaped_discard_error(_http(404)) is None
    outage = escaped_discard_error(TimeoutError())
    assert type(outage) is VerificationProviderError
    assert isinstance(escaped_discard_error(_http(409)), DiscardRefused)
    assert isinstance(escaped_discard_error(KeyError("x")), DiscardRefused)
    own = VerificationProviderError("x")
    assert escaped_discard_error(own) is own


async def test_counted_discard() -> None:
    """An error escaping a discard call counts as escaped_discard_error."""
    from hailhq.core.providers.verification.base import (
        DiscardRefused,
        VerificationProviderError,
        counted_discard,
    )

    async def fails(exc):
        raise exc

    async def works():
        return {"kept_brand_id": "b"}

    assert await counted_discard(works()) == {"kept_brand_id": "b"}
    assert await counted_discard(fails(_http(404))) is None
    with pytest.raises(DiscardRefused) as refused:
        await counted_discard(fails(KeyError("x")))
    assert isinstance(refused.value.__cause__, KeyError)
    with pytest.raises(VerificationProviderError) as outage:
        await counted_discard(fails(TimeoutError()))
    assert not isinstance(outage.value, DiscardRefused)


ORG = uuid4()


async def _pbx_number(session, **conn_over):
    fields = {
        "organization_id": ORG,
        "label": "Main office",
        "inbound_username": f"hail-{uuid4().hex[:12]}",
        "encrypted_inbound_password": "token",
        "default_region": "US",
    }
    fields.update(conn_over)
    conn = SipConnection(**fields)
    session.add(conn)
    await session.flush()
    number = PhoneNumber(
        organization_id=ORG,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="pbx",
        sip_connection_id=conn.id,
    )
    session.add(number)
    await session.commit()
    return number


def _carrier_number(provider: str) -> PhoneNumber:
    return PhoneNumber(
        organization_id=ORG,
        e164="+14155550101",
        country_code="US",
        number_type="local",
        provider=provider,
    )


async def test_voice_route_pbx_uses_connection_outbound_trunk(async_session) -> None:
    number = await _pbx_number(async_session, livekit_outbound_trunk_id="ST_out_pbx")
    assert await carrier_routing.voice_route(async_session, number) == (
        "ST_out_pbx",
        {},
    )


async def test_voice_route_pbx_without_host_raises(async_session) -> None:
    number = await _pbx_number(
        async_session, pbx_host=None, livekit_outbound_trunk_id=None
    )
    with pytest.raises(ValueError, match="no address for calls out"):
        await carrier_routing.voice_route(async_session, number)


async def test_voice_route_carrier_unchanged(async_session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "livekit_didww_sip_outbound_trunk_id", "ST_dw")
    route = await carrier_routing.voice_route(async_session, _carrier_number("didww"))
    assert route == ("ST_dw", {})


async def test_inbound_trunk_pbx_uses_connection_trunk(async_session) -> None:
    number = await _pbx_number(async_session, livekit_inbound_trunk_id="ST_in_pbx")
    assert await carrier_routing.inbound_trunk(async_session, number) == "ST_in_pbx"


async def test_inbound_trunk_pbx_without_trunk_raises(async_session) -> None:
    number = await _pbx_number(async_session, livekit_inbound_trunk_id=None)
    with pytest.raises(ValueError):
        await carrier_routing.inbound_trunk(async_session, number)


async def test_inbound_trunk_carrier_unchanged(async_session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in")
    assert (
        await carrier_routing.inbound_trunk(async_session, _carrier_number("twilio"))
        == "ST_in"
    )


def test_pbx_is_not_a_carrier() -> None:
    assert carrier_routing.PBX not in CARRIERS
