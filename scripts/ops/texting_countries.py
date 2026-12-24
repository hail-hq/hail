"""Which countries to allow for texts at Twilio, and a script that ticks them.

Run from the repo root of a checkout whose ``.env`` holds the Twilio keys
(read only: it reads Twilio's own country names):

    uv run python scripts/ops/texting_countries.py --us 2 --ca 3.5 --other 20
    uv run python scripts/ops/texting_countries.py --us 2 --ca 3.5 --other 20 --js

``--us``, ``--ca`` and ``--other`` are what a customer pays for one text
segment, in US cents. A country is listed when a Hail sender reaches it and
Twilio's highest price there is no more than that.

Without ``--js`` it prints the countries: allow, too dear, leave off. With
``--js`` it prints the script to paste in the browser console on Twilio's
Geo Permissions page. Twilio changes these settings only in its Console. The
script ticks boxes and never clears one; a person saves.

Runbook: docs/operations/texting-countries.md.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping

import phonenumbers
from hailhq.core.config import settings
from hailhq.core.pricing_tier import classify_pricing_tier
from hailhq.core.sender_id import shows_sender_id
from hailhq.core.sms_prices import PRICE_MICROS
from hailhq.core.sms_reach import number_can_text, texting_number_sold
from phonenumbers import PhoneNumberFormat, PhoneNumberType, geocoder
from twilio.rest import Client

# Names the Geo Permissions page uses that neither the carrier's price list
# nor the phone number library has.
_PAGE_NAMES = {"MO": "Macau", "TR": "Turkiye"}

# Ticks every listed country it finds. Names are compared without accents,
# case, signs, words in brackets or a calling code. One box can stand for
# several places ("Finland/Aland Islands"): it is ticked when its first place
# is listed, and named in the report.
_JS = """(async () => {
  const WANT = __WANT__;
  const norm = (s) => s.normalize("NFD").replace(/[\\u0300-\\u036f]/g, "")
    .replace(/high risk/gi, " ").replace(/\\([^)]*\\)/g, " ").replace(/\\+[\\d\\s-]+/g, " ")
    .toLowerCase().replace(/&/g, " and ").replace(/[^a-z]+/g, " ").replace(/\\bst\\b/g, "saint").trim();
  const byName = new Map();
  for (const [code, names] of Object.entries(WANT)) for (const n of names) byName.set(norm(n), code);
  const SEL = 'input[type="checkbox"], [role="checkbox"]';
  const isOn = (b) => b.matches("input") ? b.checked : b.getAttribute("aria-checked") === "true";
  const texts = (box) => {
    const out = [box.getAttribute("aria-label")];
    for (const id of (box.getAttribute("aria-labelledby") || "").split(/\\s+/)) {
      if (id) out.push(document.getElementById(id)?.textContent);
    }
    for (const l of box.labels || []) out.push(l.textContent);
    // The row: every parent that holds this one box only.
    for (let el = box.parentElement; el && el.querySelectorAll(SEL).length === 1; el = el.parentElement) {
      out.push(el.textContent);
      for (const c of el.querySelectorAll("*")) if (!c.children.length) out.push(c.textContent);
    }
    return out.filter(Boolean);
  };
  // The listed countries a box stands for, and its text when it names several places.
  const find = (box) => {
    const all = texts(box);
    const whole = all.map((t) => byName.get(norm(t))).find(Boolean);
    const shared = all.find((t) => t.includes("/") && (whole || byName.has(norm(t.split("/")[0]))));
    if (!shared) return { codes: whole ? [whole] : [] };
    const parts = shared.split("/").map((t) => byName.get(norm(t)));
    return { codes: [...new Set([whole, ...parts].filter(Boolean))], shared: shared.trim() };
  };
  const ticked = [], already = [], blocked = [], clicked = new Set(), seen = new Set(), several = new Set();
  const boxes = [...document.querySelectorAll(SEL)];
  for (const box of boxes) {
    const { codes, shared } = find(box);
    if (!codes.length) continue;
    if (shared) several.add(shared);
    const on = isOn(box);
    if (!on) box.click();
    for (const code of codes) {
      seen.add(code);
      if (on) already.push(WANT[code][0]);
      else clicked.add(code);
    }
  }
  // The page may draw its boxes again after a click: read them once more.
  await new Promise((done) => setTimeout(done, 1000));
  const after = new Map();
  for (const box of document.querySelectorAll(SEL)) {
    for (const code of find(box).codes) {
      if (clicked.has(code)) after.set(code, isOn(box) && after.get(code) !== false);
    }
  }
  // A box that is gone counts as not ticked, so a person checks it.
  for (const code of clicked) (after.get(code) ? ticked : blocked).push(WANT[code][0]);
  const missing = Object.entries(WANT).filter(([c]) => !seen.has(c)).map(([, n]) => n[0]);
  const report = { boxes: boxes.length, ticked, already, blocked, missing, several: [...several] };
  console.log(`Ticked ${ticked.length}, already on ${already.length}, not ticked ${blocked.length}, not found ${missing.length} of ${Object.keys(WANT).length}.`);
  if (missing.length) console.log("Not found: " + missing.join(", "));
  if (blocked.length) console.log("Not ticked: " + blocked.join(", "));
  if (several.size) console.log("One box for several places: " + [...several].join(", "));
  console.log("Nothing is saved yet.");
  return report;
})();
"""


def _example(region: str) -> str:
    number = phonenumbers.example_number_for_type(
        region, PhoneNumberType.MOBILE
    ) or phonenumbers.example_number(region)
    if number is None:
        raise ValueError(f"no example number for {region}")
    return phonenumbers.format_number(number, PhoneNumberFormat.E164)


def reached(e164: str) -> bool:
    """A Hail sender name, a US number or a number Hail sells texts it."""
    return (
        shows_sender_id(e164, "twilio")
        or number_can_text("twilio", "US", e164)
        or texting_number_sold(e164)
    )


def sort_countries(customer_cents: Mapping[str, float]) -> dict[str, list[str]]:
    """Every region: ``allow``, ``dear`` (one segment can cost more than the
    customer pays) or ``off`` (no sender reaches it, or no known price).
    ``customer_cents``: per :func:`classify_pricing_tier` tier."""
    prices = PRICE_MICROS["twilio"]
    out: dict[str, list[str]] = {"allow": [], "dear": [], "off": []}
    for region in sorted(phonenumbers.SUPPORTED_REGIONS):
        e164 = _example(region)
        price = prices.get(region)
        # The US and Canada: a registered number texts its own country.
        if price is None or not (region in {"US", "CA"} or reached(e164)):
            out["off"].append(region)
        elif price <= customer_cents[classify_pricing_tier(e164)] * 10_000:
            out["allow"].append(region)
        else:
            out["dear"].append(region)
    return out


def country_name(region: str) -> str:
    # country_name_for_number answers "" for an example number that two
    # regions share (Norway, Australia), so ask for the region itself.
    return geocoder._region_display_name(region, "en") or region


def console_script(regions: list[str], carrier_names: Mapping[str, str]) -> str:
    """The browser script. Each region has its names: the carrier's own one
    first, as its Console shows it."""
    want = {}
    for region in regions:
        names = [
            carrier_names.get(region) or "",
            country_name(region),
            _PAGE_NAMES.get(region, ""),
        ]
        # Never a bare code: "NO" would match a cell that says "No".
        found = list(dict.fromkeys(n for n in names if n and n != region))
        # No name known: matches nothing, so the script reports it not found.
        want[region] = found or [f"country code {region}"]
    return _JS.replace("__WANT__", json.dumps(want, ensure_ascii=False))


def carrier_country_names() -> dict[str, str]:
    client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
    return {
        c.iso_country: c.country for c in client.pricing.v1.messaging.countries.list()
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    for tier, what in (("us", "the US"), ("ca", "Canada"), ("other", "elsewhere")):
        parser.add_argument(
            f"--{tier}",
            type=float,
            required=True,
            help=f"cents a customer pays for one text segment to {what}",
        )
    parser.add_argument(
        "--js", action="store_true", help="print the script for the browser console"
    )
    args = parser.parse_args(argv)
    found = sort_countries({"us": args.us, "ca": args.ca, "row": args.other})
    if args.js:
        print(console_script(found["allow"], carrier_country_names()))
        return 0
    for group, title in (
        ("allow", "Allow"),
        ("dear", "One text can cost more than the customer pays"),
        ("off", "Leave off: no sender reaches it, or no known price"),
    ):
        names = sorted(country_name(r) for r in found[group])
        print(f"{title} ({len(names)}): {', '.join(names)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
