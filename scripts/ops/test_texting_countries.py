"""Tests for scripts/ops/texting_countries.py."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import phonenumbers
import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "texting_countries", HERE / "texting_countries.py"
)
tc = importlib.util.module_from_spec(spec)
sys.modules["texting_countries"] = tc
spec.loader.exec_module(tc)


@pytest.fixture
def prices(monkeypatch):
    def set_prices(**micros):
        monkeypatch.setitem(tc.PRICE_MICROS, "twilio", micros)

    return set_prices


def test_a_country_is_allowed_up_to_what_the_customer_pays(prices, monkeypatch):
    monkeypatch.setattr(tc, "reached", lambda e164: True)
    prices(DE=100_000, FR=100_001)
    found = tc.sort_countries({"us": 1, "ca": 1, "row": 10})
    assert found["allow"] == ["DE"]
    assert found["dear"] == ["FR"]


def test_a_us_territory_counts_at_the_us_price(prices, monkeypatch):
    monkeypatch.setattr(tc, "reached", lambda e164: True)
    prices(PR=50_000, US=10_000)
    found = tc.sort_countries({"us": 1, "ca": 1, "row": 10})
    assert found["allow"] == ["US"]
    assert found["dear"] == ["PR"]


def test_no_sender_or_no_price_stays_off(prices, monkeypatch):
    monkeypatch.setattr(tc, "reached", lambda e164: not e164.startswith("+49"))
    prices(DE=1, FR=1)
    found = tc.sort_countries({"us": 1, "ca": 1, "row": 10})
    assert found["allow"] == ["FR"]
    assert "DE" in found["off"] and "IT" in found["off"]


def test_every_region_is_in_one_group():
    found = tc.sort_countries({"us": 1, "ca": 1, "row": 10})
    regions = [r for group in found.values() for r in group]
    assert sorted(regions) == sorted(phonenumbers.SUPPORTED_REGIONS)


def test_the_script_holds_the_carrier_name_and_the_usual_name():
    js = tc.console_script(["KR", "SE"], {"KR": "Korea Republic of"})
    want = json.loads(re.search(r"const WANT = (.*);\n", js).group(1))
    assert want == {"KR": ["Korea Republic of", "South Korea"], "SE": ["Sweden"]}
    assert "__WANT__" not in js


def test_prints_the_groups_without_asking_the_carrier(monkeypatch, capsys):
    def fail():
        raise AssertionError("the plain list needs no carrier call")

    monkeypatch.setattr(tc, "carrier_country_names", fail)
    assert tc.main(["--us", "1", "--ca", "1", "--other", "10"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Allow (") and "Leave off" in out


def test_no_country_goes_by_its_bare_code():
    regions = tc.sort_countries({"us": 100, "ca": 100, "row": 100})["allow"]
    js = tc.console_script(regions, {})
    want = json.loads(re.search(r"const WANT = (.*);\n", js).group(1))
    assert want["NO"] == ["Norway"]
    assert [r for r, names in want.items() if not names or r in names] == []
    assert want["XK"] == ["country code XK"]
