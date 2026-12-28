"""Which ways to offer a phone check code, and what a code call costs."""

import json

import pytest
import responses
from hailhq.core import code_methods, voice_rates
from hailhq.core.carrier_routing import calls_allowed
from hailhq.core.code_methods import CHEAP_CODE_MICROS, offered_methods
from hailhq.core.config import settings
from hailhq.core.providers.voice import twilio

CHEAP, DEAR, DEARER = CHEAP_CODE_MICROS, CHEAP_CODE_MICROS + 1, CHEAP_CODE_MICROS + 2


@pytest.mark.parametrize(
    "costs, offered",
    [
        ({"sms": CHEAP, "call": CHEAP}, ["sms", "call"]),
        ({"sms": CHEAP, "call": DEAR}, ["sms"]),
        ({"sms": DEAR, "call": CHEAP}, ["call"]),
        ({"sms": DEAR, "call": DEARER}, ["sms"]),
        ({"sms": DEARER, "call": DEAR}, ["call"]),
        # No listed price counts as cheap.
        ({"sms": None, "call": CHEAP}, ["sms", "call"]),
        ({"sms": DEAR, "call": None}, ["call"]),
        # The only way to the phone, at any price.
        ({"sms": DEAR}, ["sms"]),
        ({"call": DEAR}, ["call"]),
        ({}, []),
    ],
)
def test_offered_methods(costs, offered):
    assert offered_methods(costs) == offered


def _rate(prefixes, callers, usd, country="FR", **extra):
    return {
        "provider": "twilio",
        "direction": "outbound",
        "country_code": country,
        "destination_prefixes": prefixes,
        "origination_prefixes": callers,
        "usd_per_minute": usd,
        **extra,
    }


@pytest.fixture
def rates(monkeypatch, tmp_path):
    (tmp_path / "voice.json").write_text(
        json.dumps(
            {
                "rates": [
                    _rate(["33"], ["ALL"], "0.01"),
                    _rate(["336"], ["ALL"], "0.16"),
                    _rate(["336"], ["ROW"], "0.12"),
                    _rate(["336"], ["44", "4"], "0.05"),
                    _rate(["336"], ["LOCAL"], "0.03"),
                    _rate(["337"], ["ALL"], "0.10", usd_per_call="0.02"),
                    _rate(["3375"], ["ALL"], "0.90", exact_match=True),
                    _rate(["338"], ["ALL"], "0.20"),
                    _rate(["338"], ["ALL"], "0.30"),
                    _rate(["49"], ["44"], "0.40", country="DE"),
                    {**_rate(["33612"], ["ALL"], "9"), "provider": "telnyx"},
                    {**_rate(["33612"], ["ALL"], "9"), "direction": "inbound"},
                ]
            }
        )
    )
    monkeypatch.setenv("HAIL_TELEPHONY_CATALOG_DIR", str(tmp_path))
    voice_rates._outbound.cache_clear()
    yield
    voice_rates._outbound.cache_clear()


@pytest.mark.parametrize(
    "caller, to, micros",
    [
        ("+12025550123", "+33123456789", 10_000),
        # The longest prefix; then LOCAL, a listed caller, ROW, ALL.
        ("+12025550123", "+33612345678", 120_000),
        ("+442079460123", "+33612345678", 50_000),
        ("+33123456789", "+33612345678", 30_000),
        # A fee for each call adds to its first minute; an exact row skips.
        ("+12025550123", "+33751234567", 120_000),
        # A tie: the higher price.
        ("+12025550123", "+33812345678", 300_000),
        # No row for this caller, or this country.
        ("+12025550123", "+4915112345678", None),
        ("+12025550123", "+390612345678", None),
    ],
)
def test_call_minute_micros(rates, caller, to, micros):
    assert voice_rates.call_minute_micros("twilio", caller, to) == micros


def test_the_committed_rates_load():
    voice_rates._outbound.cache_clear()
    assert voice_rates.call_minute_micros("twilio", "+12025550123", "+12025550124")


async def test_unreadable_rates_are_an_unknown_cost(monkeypatch, tmp_path):
    monkeypatch.setenv("HAIL_TELEPHONY_CATALOG_DIR", str(tmp_path))
    voice_rates._outbound.cache_clear()
    reach = code_methods.CallReach(((None, "twilio", "+12025550123"),), ())
    assert await code_methods.call_cost_micros(reach, "+33612345678") is None


@pytest.fixture
def account(monkeypatch):
    monkeypatch.setattr(settings, "twilio_account_sid", "AC" + "0" * 32)
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(twilio, "_calls_allowed", {})


URL = "https://voice.twilio.com/v1/DialingPermissions/Countries/FR"


@pytest.mark.parametrize(
    "reply, allowed",
    [
        ({"json": {"low_risk_numbers_enabled": True}}, True),
        ({"json": {"low_risk_numbers_enabled": False}}, False),
        # An answer that cannot be read counts as yes.
        ({"status": 500, "json": {}}, True),
        ({"body": TimeoutError()}, True),
    ],
)
@responses.activate
def test_calls_allowed_reads_once(account, reply, allowed):
    import asyncio

    responses.get(URL, **reply)

    async def ask():
        return [await calls_allowed("twilio", "FR") for _ in range(2)]

    assert asyncio.run(ask()) == [allowed, allowed]
    assert len(responses.calls) == 1


async def test_a_carrier_with_no_such_setting_is_allowed():
    assert await calls_allowed("telnyx", "FR")
    assert await calls_allowed("pbx", "FR")


@pytest.fixture
def us_rates(monkeypatch, tmp_path):
    (tmp_path / "voice.json").write_text(
        json.dumps(
            {
                "rates": [
                    _rate(["1"], ["ALL"], "0.01", country="US"),
                    _rate(["1907"], ["ALL"], "0.30", country="US"),
                    _rate(["1204"], ["ALL"], "0.50", country="CA"),
                    _rate(["33"], ["ALL"], "0.01"),
                    _rate(["336"], ["ALL"], "0.16"),
                ]
            }
        )
    )
    monkeypatch.setenv("HAIL_TELEPHONY_CATALOG_DIR", str(tmp_path))
    voice_rates._outbound.cache_clear()
    yield
    voice_rates._outbound.cache_clear()


@pytest.mark.parametrize(
    "to, micros",
    [
        # The line type is known: the rate that covers the number.
        ("+33123456789", 10_000),
        ("+33612345678", 160_000),
        # Unknown (a US number may be a mobile or a landline): the highest
        # rate of its country, never another country's on the same code.
        ("+12025550123", 300_000),
    ],
)
def test_worst_minute_micros(us_rates, to, micros):
    assert voice_rates.worst_minute_micros("twilio", "+12025550100", to) == micros
