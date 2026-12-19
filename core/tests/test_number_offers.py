import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.core import number_offers, telephony_catalog

VOICE = "hailhq.core.providers.voice"


async def test_discover_asks_didww(monkeypatch):
    calls = {}
    for name in ("twilio", "telnyx", "didww"):
        calls[name] = AsyncMock(return_value=[])
    monkeypatch.setattr(f"{VOICE}.twilio.twilio_offers", calls["twilio"])
    monkeypatch.setattr(f"{VOICE}.telnyx.telnyx_offers", calls["telnyx"])
    monkeypatch.setattr(f"{VOICE}.didww.didww_offers", calls["didww"])
    offers, unavailable = await number_offers.discover_offers(
        uuid4(), "PT", "national", ["voice"]
    )
    assert offers == [] and unavailable == []
    calls["didww"].assert_awaited_once()
    assert number_offers.PROVIDERS == ("twilio", "telnyx", "didww")


async def test_discover_reports_didww_outage(monkeypatch):
    monkeypatch.setattr(f"{VOICE}.twilio.twilio_offers", AsyncMock(return_value=[]))
    monkeypatch.setattr(f"{VOICE}.telnyx.telnyx_offers", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        f"{VOICE}.didww.didww_offers", AsyncMock(side_effect=RuntimeError("down"))
    )
    _, unavailable = await number_offers.discover_offers(
        uuid4(), "PT", "national", ["voice"]
    )
    assert unavailable == ["didww"]


async def test_discover_passes_each_carrier_its_own_approvals(monkeypatch):
    from hailhq.core.carrier_offer import Approval

    calls = {name: AsyncMock(return_value=[]) for name in ("twilio", "telnyx", "didww")}
    monkeypatch.setattr(f"{VOICE}.twilio.twilio_offers", calls["twilio"])
    monkeypatch.setattr(f"{VOICE}.telnyx.telnyx_offers", calls["telnyx"])
    monkeypatch.setattr(f"{VOICE}.didww.didww_offers", calls["didww"])
    person = Approval(row_id=uuid4(), subject_type="person", verification_id="BU1")
    await number_offers.discover_offers(
        uuid4(), "DE", "mobile", ["voice"], approvals={"twilio": [person]}
    )
    assert calls["twilio"].await_args.kwargs["approvals"] == [person]
    assert calls["telnyx"].await_args.kwargs["approvals"] == []


def _stub_carriers(monkeypatch):
    calls = {name: AsyncMock(return_value=[]) for name in ("twilio", "telnyx", "didww")}
    monkeypatch.setattr(f"{VOICE}.twilio.twilio_offers", calls["twilio"])
    monkeypatch.setattr(f"{VOICE}.telnyx.telnyx_offers", calls["telnyx"])
    monkeypatch.setattr(f"{VOICE}.didww.didww_offers", calls["didww"])
    return calls


async def test_toll_free_sms_quote_asks_only_carriers_hail_can_verify(monkeypatch):
    # Every +1 country shares one toll-free range, and Hail verifies texting
    # on it with Twilio only. A Telnyx toll-free number bought for SMS could
    # never text.
    for country in ("US", "CA", "BM", "PR"):
        calls = _stub_carriers(monkeypatch)
        _, unavailable = await number_offers.discover_offers(
            uuid4(), country, "toll_free", ["voice", "sms"]
        )
        assert unavailable == []
        calls["twilio"].assert_awaited_once()
        calls["telnyx"].assert_not_awaited()
        calls["didww"].assert_not_awaited()


async def test_toll_free_calls_only_quote_asks_every_carrier(monkeypatch):
    calls = _stub_carriers(monkeypatch)
    await number_offers.discover_offers(uuid4(), "US", "toll_free", ["voice"])
    for name in ("twilio", "telnyx", "didww"):
        calls[name].assert_awaited_once()


async def test_non_toll_free_sms_quote_asks_every_carrier(monkeypatch):
    calls = _stub_carriers(monkeypatch)
    await number_offers.discover_offers(uuid4(), "US", "local", ["voice", "sms"])
    for name in ("twilio", "telnyx", "didww"):
        calls[name].assert_awaited_once()


def test_toll_free_sms_ok():
    ok = number_offers.toll_free_sms_ok
    assert ok("twilio", "US", "toll_free", ["sms"])
    assert not ok("telnyx", "US", "toll_free", ["sms"])
    assert not ok("telnyx", "CA", "toll_free", ["voice", "sms"])
    assert ok("telnyx", "US", "toll_free", ["voice"])
    assert ok("telnyx", "US", "local", ["sms"])
    # A +1 country shares the US and Canadian toll-free range.
    assert not ok("telnyx", "BM", "toll_free", ["voice", "sms"])
    assert ok("telnyx", "BM", "toll_free", ["voice"])
    # Outside +1 the toll-free verification does not apply.
    assert ok("telnyx", "GB", "toll_free", ["sms"])


def test_by_request_toll_free_sms_skips_carriers_hail_cannot_verify(
    tmp_path, monkeypatch
):
    import json

    from hailhq.core import telephony_catalog

    row = {
        "country_code": "US",
        "number_type": "toll_free",
        "usd_per_month": "1.00",
        "voice": True,
        "sms": True,
        "mms": False,
        "by_request": True,
    }
    (tmp_path / "twilio.json").write_text(json.dumps({"numbers": []}))
    (tmp_path / "telnyx.json").write_text(json.dumps({"numbers": [row]}))
    (tmp_path / "didww.json").write_text(json.dumps({"numbers": []}))
    monkeypatch.setenv("HAIL_TELEPHONY_CATALOG_DIR", str(tmp_path))
    telephony_catalog._load.cache_clear()
    try:
        assert (
            number_offers.by_request_offers("US", "toll_free", ["voice", "sms"]) == []
        )
        (asked,) = number_offers.by_request_offers("US", "toll_free", ["voice"])
        assert asked.provider == "telnyx"
    finally:
        telephony_catalog._load.cache_clear()


async def test_calls_only_toll_free_offer_never_shows_sms_hail_cannot_verify(
    monkeypatch,
):
    from hailhq.core.carrier_offer import CarrierOffer

    def offer(provider: str) -> CarrierOffer:
        return CarrierOffer(
            provider=provider,
            e164="+18005550100",
            country_code="US",
            number_type="toll_free",
            capabilities=["voice", "sms"],
            monthly_cents=110,
            setup_cents=100,
            readiness="ready",
        )

    calls = _stub_carriers(monkeypatch)
    calls["twilio"].return_value = [offer("twilio")]
    calls["telnyx"].return_value = [offer("telnyx")]
    offers, _ = await number_offers.discover_offers(
        uuid4(), "US", "toll_free", ["voice"]
    )
    caps = {o.provider: o.capabilities for o in offers}
    assert caps == {"twilio": ["voice", "sms"], "telnyx": ["voice"]}


def test_by_request_never_offers_a_not_sold_row(tmp_path, monkeypatch):
    # Telnyx declines private individuals for UK numbers. Should the sync
    # ever mark a Telnyx GB local row by request, it is still not offered.
    row = {
        "country_code": "GB",
        "number_type": "local",
        "usd_per_month": "1.00",
        "voice": True,
        "sms": False,
        "mms": False,
        "verification_required": True,
        "by_request": True,
    }
    (tmp_path / "twilio.json").write_text(json.dumps({"numbers": []}))
    (tmp_path / "telnyx.json").write_text(json.dumps({"numbers": [row]}))
    (tmp_path / "didww.json").write_text(json.dumps({"numbers": [row]}))
    monkeypatch.setenv("HAIL_TELEPHONY_CATALOG_DIR", str(tmp_path))
    telephony_catalog._load.cache_clear()
    try:
        (local,) = number_offers.by_request_offers("GB", "local", ["voice"])
        assert local.provider == "didww"
    finally:
        telephony_catalog._load.cache_clear()


def _stub_stock(monkeypatch, **answers):
    calls = {
        name: AsyncMock(return_value=answers.get(name, []))
        for name in ("twilio", "telnyx", "didww")
    }
    for name, mock in calls.items():
        monkeypatch.setattr(f"{VOICE}.{name}.{name}_stock", mock)
    return calls


async def test_discover_stock_gives_regions_from_every_carrier(monkeypatch):
    calls = _stub_stock(monkeypatch, twilio=["NY"], telnyx=["NJ", None])
    regions, unavailable = await number_offers.discover_stock(
        "US", "local", ["voice"], city="New York", region="NY", count=5
    )
    # The state was asked: the carrier filtered by it.
    assert sorted(regions, key=str) == ["NJ", "NY", None]
    assert unavailable == []
    for mock in calls.values():
        mock.assert_awaited_once()
        assert mock.await_args.args[:3] == ("US", "local", ["voice"])
        assert mock.await_args.kwargs == {
            "city": "New York",
            "region": "NY",
            "count": 5,
        }


async def test_discover_stock_asks_only_the_carriers_given(monkeypatch):
    calls = _stub_stock(monkeypatch)
    await number_offers.discover_stock("GB", "local", ["voice"], providers=["didww"])
    calls["didww"].assert_awaited_once()
    calls["twilio"].assert_not_awaited()
    calls["telnyx"].assert_not_awaited()


async def test_discover_stock_reports_a_failed_carrier(monkeypatch):
    calls = _stub_stock(monkeypatch, twilio=["TX"])
    calls["telnyx"].side_effect = RuntimeError("down")
    regions, unavailable = await number_offers.discover_stock("US", "local", ["voice"])
    assert regions == ["TX"]
    assert unavailable == ["telnyx"]


async def test_discover_stock_raises_a_cancelled_carrier_call(monkeypatch):
    calls = _stub_stock(monkeypatch)
    calls["twilio"].side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await number_offers.discover_stock("US", "local", ["voice"])


async def test_discover_stock_uses_the_toll_free_sms_rule(monkeypatch):
    calls = _stub_stock(monkeypatch)
    await number_offers.discover_stock("US", "toll_free", ["voice", "sms"])
    calls["twilio"].assert_awaited_once()
    calls["telnyx"].assert_not_awaited()
    calls["didww"].assert_not_awaited()


# --------------------------------------------------------------------------- #
# A city carriers file under another name
# --------------------------------------------------------------------------- #


async def test_a_carrier_with_nothing_under_the_name_is_asked_its_own_names(
    monkeypatch,
):
    """Telnyx files New York as "NEW YORK CITY" and Twilio as "New York
    City Zone": a carrier that finds nothing by the city's name is asked by
    those names. A carrier that found numbers is not asked again."""
    names = AsyncMock(return_value=["NEW YORK CITY"])
    monkeypatch.setattr(number_offers.carrier_places, "other_names", names)

    async def twilio(country, kind, caps, city=None, region=None, count=None):
        return ["NY"] if city == "New York City Zone" else []

    async def telnyx(country, kind, caps, client, city=None, region=None, count=None):
        return ["NY", "NY"] if city == "New York City" else []

    calls = _stub_stock(monkeypatch, didww=["NY"])
    calls["twilio"].side_effect = twilio
    calls["telnyx"].side_effect = telnyx

    regions, unavailable = await number_offers.discover_stock(
        "US", "local", ["voice"], city="New York", region="NY"
    )

    assert sorted(regions) == ["NY"] * 4
    assert unavailable == []
    names.assert_awaited_once_with("US", "NY", "New York")
    assert [c.kwargs["city"] for c in calls["twilio"].await_args_list] == [
        "New York",
        "New York City",
        "New York City Zone",
    ]
    assert [c.kwargs["city"] for c in calls["telnyx"].await_args_list] == [
        "New York",
        "New York City",
    ]
    assert [c.kwargs["city"] for c in calls["didww"].await_args_list] == ["New York"]


async def test_no_other_names_asked_when_every_carrier_found_numbers(monkeypatch):
    names = AsyncMock(return_value=["NEW YORK CITY"])
    monkeypatch.setattr(number_offers.carrier_places, "other_names", names)
    _stub_stock(monkeypatch, twilio=["NY"], telnyx=["NY"], didww=["NY"])

    await number_offers.discover_stock(
        "US", "local", ["voice"], city="New York", region="NY"
    )

    names.assert_not_awaited()


async def test_a_failed_other_name_search_keeps_the_carrier(monkeypatch):
    """The carrier answered for the city's name: a failure under another
    name is logged, and the next name is tried."""
    monkeypatch.setattr(
        number_offers.carrier_places,
        "other_names",
        AsyncMock(return_value=["NEW YORK CITY", "NEW YORK METRO"]),
    )
    calls = _stub_stock(monkeypatch)

    async def telnyx(country, kind, caps, client, city=None, region=None, count=None):
        if city == "New York City":
            raise RuntimeError("down")
        return ["NY"] if city == "New York Metro" else []

    calls["telnyx"].side_effect = telnyx

    regions, unavailable = await number_offers.discover_stock(
        "US", "local", ["voice"], providers=["telnyx"], city="New York", region="NY"
    )

    assert (regions, unavailable) == (["NY"], [])


async def test_unknown_other_names_leave_an_empty_answer_unfinished(monkeypatch):
    """The names carriers use could not be read: a carrier that found
    nothing under the city's name counts as not answered, so the place
    search does not keep that answer."""
    monkeypatch.setattr(
        number_offers.carrier_places, "other_names", AsyncMock(return_value=None)
    )
    _stub_stock(monkeypatch, twilio=["NY"])

    regions, unavailable = await number_offers.discover_stock(
        "US", "local", ["voice"], city="New York", region="NY"
    )

    assert regions == ["NY"]
    assert sorted(unavailable) == ["didww", "telnyx"]


@pytest.mark.parametrize(
    ("country", "city", "region", "kept"),
    [
        # A US city with no state asked: a number with no state names no city.
        ("US", "Austin", None, ["TX"]),
        # The state asked: the carrier filtered by it.
        ("US", "Austin", "TX", ["TX", None]),
        # No city asked: every number counts.
        ("US", None, None, ["TX", None]),
        # Outside the US and Canada numbers have no state.
        ("GB", "London", None, ["TX", None]),
    ],
)
async def test_a_number_with_no_state_counts_only_where_states_do_not_apply(
    monkeypatch, country, city, region, kept
):
    _stub_stock(monkeypatch, twilio=["TX", None])

    regions, _ = await number_offers.discover_stock(
        country, "local", ["voice"], providers=["twilio"], city=city, region=region
    )

    assert regions == kept


async def test_every_other_name_search_failing_fails_the_carrier(monkeypatch):
    """No search under another name answered: the carrier did not answer,
    so an empty answer is not kept as final."""
    monkeypatch.setattr(
        number_offers.carrier_places,
        "other_names",
        AsyncMock(return_value=["NEW YORK CITY"]),
    )
    calls = _stub_stock(monkeypatch)

    async def twilio(country, kind, caps, city=None, region=None, count=None):
        if city != "New York":
            raise RuntimeError("rate limited")
        return []

    calls["twilio"].side_effect = twilio

    regions, unavailable = await number_offers.discover_stock(
        "US", "local", ["voice"], providers=["twilio"], city="New York", region="NY"
    )

    assert (regions, unavailable) == ([], ["twilio"])
    assert [c.kwargs["city"] for c in calls["twilio"].await_args_list] == [
        "New York",
        "New York City",
        "New York City Zone",
    ]


async def test_one_failed_other_name_with_none_found_fails_the_carrier(
    monkeypatch,
):
    """One name answered with nothing, another failed: the failed one could
    have had numbers, so the carrier counts as not answered."""
    monkeypatch.setattr(
        number_offers.carrier_places,
        "other_names",
        AsyncMock(return_value=["NEW YORK CITY"]),
    )
    calls = _stub_stock(monkeypatch)

    async def twilio(country, kind, caps, city=None, region=None, count=None):
        if city == "New York City Zone":
            raise RuntimeError("rate limited")
        return []

    calls["twilio"].side_effect = twilio

    regions, unavailable = await number_offers.discover_stock(
        "US", "local", ["voice"], providers=["twilio"], city="New York", region="NY"
    )

    assert (regions, unavailable) == ([], ["twilio"])


async def test_a_quote_with_unknown_other_names_offers_a_retry(monkeypatch):
    """The quote counts carriers as not answered, as the place search does,
    so a place shown in stock does not quote a final "no numbers"."""
    monkeypatch.setattr(
        number_offers.carrier_places, "other_names", AsyncMock(return_value=None)
    )
    _stub_carriers(monkeypatch)

    offers, unavailable = await number_offers.discover_offers(
        uuid4(), "US", "local", ["voice"], city="New York", region="NY"
    )

    assert offers == []
    assert sorted(unavailable) == ["didww", "telnyx", "twilio"]


def test_a_zoned_name_gets_no_second_zone():
    assert number_offers._spellings("twilio", ["MONTREAL ZONE 2"]) == [
        "Montreal Zone 2"
    ]
    # Twilio writes "Zone" where Telnyx writes "ZN".
    assert number_offers._spellings("twilio", ["NEW YORK CITY ZN"]) == [
        "New York City Zone"
    ]
    # An apostrophe does not start a word.
    assert number_offers._spellings("telnyx", ["ST. JOHN'S"]) == ["St. John's"]
    assert number_offers._spellings("telnyx", ["OTTAWA-HULL"]) == ["Ottawa-Hull"]
    assert number_offers._spellings("twilio", ["NEW YORK CITY"]) == [
        "New York City",
        "New York City Zone",
    ]
    assert number_offers._spellings("telnyx", ["NEW YORK CITY"]) == ["New York City"]
