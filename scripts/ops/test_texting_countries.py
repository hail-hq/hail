"""Tests for scripts/ops/texting_countries.py."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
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


def test_the_us_and_canada_need_no_sender(prices, monkeypatch):
    monkeypatch.setattr(tc, "reached", lambda e164: False)
    prices(US=1, CA=1, DE=1)
    assert tc.sort_countries()["allow"] == ["CA", "US"]


def test_no_sender_or_no_price_stays_off(prices, monkeypatch):
    monkeypatch.setattr(tc, "reached", lambda e164: not e164.startswith("+49"))
    prices(DE=1, FR=1)
    found = tc.sort_countries()
    assert found["allow"] == ["FR"]
    assert "DE" in found["off"] and "IT" in found["off"]


def test_every_region_is_in_one_group():
    found = tc.sort_countries()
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
    assert tc.main([]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Allow") and "Leave off" in out


def test_the_list_shows_the_highest_price_of_an_allowed_country(prices, capsys):
    prices(US=8_300)
    assert tc.main([]) == 0
    assert "United States (US) $0.0083" in capsys.readouterr().out


def test_the_script_ticks_only_the_chosen_countries(monkeypatch, capsys):
    monkeypatch.setattr(tc, "carrier_country_names", dict)
    assert tc.main(["--js", "se", "US"]) == 0
    want = json.loads(re.search(r"const WANT = (.*);\n", capsys.readouterr().out)[1])
    assert set(want) == {"SE", "US"}


def test_a_country_no_sender_reaches_cannot_be_chosen(monkeypatch, capsys):
    monkeypatch.setattr(tc, "reached", lambda e164: False)
    with pytest.raises(SystemExit):
        tc.main(["--js", "SE"])
    assert "not in the allow list: SE" in capsys.readouterr().err


def test_no_country_goes_by_its_bare_code():
    regions = tc.sort_countries()["allow"]
    js = tc.console_script(regions, {})
    want = json.loads(re.search(r"const WANT = (.*);\n", js).group(1))
    assert want["NO"] == ["Norway"]
    assert [r for r, names in want.items() if not names or r in names] == []
    assert want["XK"] == ["country code XK"]


def test_the_script_holds_the_name_only_the_page_uses():
    js = tc.console_script(["MO", "TR"], {})
    want = json.loads(re.search(r"const WANT = (.*);\n", js).group(1))
    assert "Macau" in want["MO"] and "Turkiye" in want["TR"]


# The page's boxes: one country, one box for several places, one not listed.
_PAGE = """
const box = (label, checked) => {
  return { checked, labels: [{ textContent: label }], parentElement: null,
    matches: () => true, getAttribute: () => null, click() { this.checked = !this.checked; } };
};
const page = [box("Sweden (+46)", false), box("Finland/Aland Islands (+358)", false),
  box("Guernsey/Jersey (+44)", false), box("Russia/Kazakhstan (+7)", false),
  box("Norway (+47)", true)];
globalThis.document = { querySelectorAll: () => page, getElementById: () => null };
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_one_box_for_several_places_is_ticked_and_named():
    js = tc.console_script(["SE", "FI", "GG", "JE", "KZ", "NO"], {})
    run = js.strip().removesuffix(";")
    out = subprocess.run(
        [
            "node",
            "-e",
            (
                f"{_PAGE}\nconst log = console.log; console.log = () => {{}};\n"
                f"{run}.then((r) => log(JSON.stringify([r, page.map((b) => b.checked)])));"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    report, checked = json.loads(out)
    # Russia comes first in its box and is not listed: that box stays off.
    assert checked == [True, True, True, False, True]
    assert sorted(report["ticked"]) == ["Finland", "Guernsey", "Jersey", "Sweden"]
    assert report["missing"] == ["Kazakhstan"]
    assert report["several"] == [
        "Finland/Aland Islands (+358)",
        "Guernsey/Jersey (+44)",
    ]
