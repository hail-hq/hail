#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["phonenumbers>=9"]
# ///
"""Regenerate core/hailhq/core/sender_id_corridors.py,
core/hailhq/core/sms_number_reach.py and core/hailhq/core/sms_prices.py from
the carriers' own per-country SMS documentation and price list::

    uv run scripts/sender_id_corridors.py
    uv run scripts/sender_id_corridors.py --prices  # only sms_prices.py

One table per carrier that can send sender-ID SMS (``sender_id_sms_carrier``
in core/hailhq/core/config.py), keyed by ISO 3166-1 alpha-2 region:

- ``twilio``: https://www.twilio.com/en-us/guidelines/<cc>/sms, the
  "Alphanumeric" table, "Twilio supported" row. "Dynamic" supported and
  "Sender ID preserved" yes -> ``custom_ok``; dynamic supported but the ID
  is replaced -> ``excluded``; not supported, only on some networks, or
  "Sender ID preserved" not stated -> ``always_number``. A region without
  a guidelines page is left out.
- ``telnyx``: https://support.telnyx.com/en/articles/6354449, the
  "Alphanumeric Sender ID maintained?" column. "Yes" -> ``custom_ok``;
  "No" (the ID is changed to ensure delivery) -> ``excluded``; anything
  needing registration, only some networks, local brands only, or "N/A"
  -> ``always_number``.

Australia is ``platform_default_only`` on Twilio by hand: the ACMA register
requires pre-registration and Hail registered ``HAIL`` there.

Number reach (``sms_number_reach.py``): which destinations a carrier's
phone number cannot text. ``twilio``: the same guideline pages, the "Long
codes and short codes" table, "Twilio supported" row. "Not Supported" in
the "Long code domestic" column blocks a number of that same country
texting it; in "Long code international", a number with another calling
code. Any other value ("Supported", "---", a missing page) blocks nothing. Telnyx publishes no such per-country table, so its numbers
are never blocked by this rule.

Prices (``sms_prices.py``): what one outbound segment costs at most in each
region, the highest network price in Twilio's public price list. Trial texts
(``hailhq.core.sms_trial``) read it to bound what one workspace's free texts
cost. Rerun with ``--prices`` when the carrier changes its prices.
"""

from __future__ import annotations

import csv
import datetime as dt
import html
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import phonenumbers

TWILIO_GUIDELINES = "https://www.twilio.com/en-us/guidelines/{cc}/sms"
TELNYX_ARTICLE = (
    "https://support.telnyx.com/en/articles/"
    "6354449-global-messaging-alphanumeric-sender-id-capabilities"
)
CORE = Path(__file__).resolve().parents[1] / "core/hailhq/core"
OUTPUT = CORE / "sender_id_corridors.py"
REACH_OUTPUT = CORE / "sms_number_reach.py"
PRICES_OUTPUT = CORE / "sms_prices.py"
TWILIO_PRICES = "https://assets.cdn.prod.twilio.com/pricing-csv/SMSPricing.csv"
HAND_SET = {
    "twilio": {
        "AU": (
            "platform_default_only",
            "ACMA register requires pre-registration; Hail registered HAIL",
        )
    }
}


def _text(fragment: str) -> str:
    plain = re.sub(r"<[^>]+>", " ", html.unescape(fragment))
    return re.sub(r"\s+", " ", plain).strip()


def _get(url: str) -> str | None:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


# --- Twilio -----------------------------------------------------------------


def _twilio_alphanumeric_table(page: str) -> tuple[str, dict[str, str]] | None:
    """(country name, {row label: Dynamic-column value}) or None."""
    plain = _text(page)
    name = re.search(r"Locale name ([A-Za-z' ,().&-]+?) ISO code", plain)
    start = page.find('id="guideline-tables"')
    tables = re.finditer(
        r"<h3[^>]*>(.*?)</h3>\s*</div>\s*<div class=\"pricing-table[^>]*>"
        r"\s*<table>(.*?)</table>",
        page[start:] if start >= 0 else page,
        re.DOTALL,
    )
    for table in tables:
        if not _text(table.group(1)).lower().startswith("alphanumeric"):
            continue
        rows = re.findall(r"<tr>(.*?)</tr>", table.group(2), re.DOTALL)
        if not rows:
            continue
        head = [_text(c) for c in re.findall(r"<th>(.*?)</th>", rows[0], re.DOTALL)]
        if "Dynamic" not in head:
            continue
        dynamic = head.index("Dynamic") - 1
        values: dict[str, str] = {}
        for row in rows[1:]:
            cells = [_text(c) for c in re.findall(r"<td>(.*?)</td>", row, re.DOTALL)]
            if len(cells) > dynamic + 1:
                label = " ".join(cells[0].split()[:2]).lower()
                values[label] = re.sub(r"\s*Learn more.*$", "", cells[dynamic + 1])
        return (name.group(1).strip() if name else ""), values
    return None


def _twilio_long_code_blocks(page: str) -> tuple[bool, bool]:
    """(domestic blocked, international blocked) from the "Long codes and
    short codes" table: True only where "Twilio supported" says "Not
    Supported". A page without the table blocks nothing."""
    start = page.find('id="guideline-tables"')
    tables = re.finditer(
        r"<h3[^>]*>(.*?)</h3>\s*</div>\s*<div class=\"pricing-table[^>]*>"
        r"\s*<table>(.*?)</table>",
        page[start:] if start >= 0 else page,
        re.DOTALL,
    )
    for table in tables:
        if not _text(table.group(1)).lower().startswith("long code"):
            continue
        rows = re.findall(r"<tr>(.*?)</tr>", table.group(2), re.DOTALL)
        if not rows:
            continue
        head = [_text(c) for c in re.findall(r"<th>(.*?)</th>", rows[0], re.DOTALL)]
        for row in rows[1:]:
            cells = [_text(c) for c in re.findall(r"<td>(.*?)</td>", row, re.DOTALL)]
            if not cells or not cells[0].lower().startswith("twilio supported"):
                continue
            values = dict(zip(head[1:], cells[1:]))
            return tuple(
                values.get(column, "").lower().startswith("not supported")
                for column in ("Long code domestic", "Long code international")
            )
    return False, False


def _twilio_classify(values: dict[str, str]) -> tuple[str, str]:
    dynamic = values.get("twilio supported", "").lower()
    preserved = (
        values.get("sender id", "") or values.get("senderid preserved", "")
    ).lower()
    if dynamic in ("supported", "suppported"):
        if preserved.startswith("no"):
            return "excluded", "Twilio rewrites dynamic sender IDs"
        if preserved.startswith("yes"):
            return "custom_ok", ""
        # Unknown counts as not kept: a dedicated number is known to work.
        return "always_number", "Twilio does not state whether the ID is kept"
    if dynamic.startswith("supported"):
        return "always_number", "only some networks accept a dynamic sender ID"
    return "always_number", "no dynamic sender ID on Twilio"


def _twilio_pages() -> dict[str, str | None]:
    regions = sorted(phonenumbers.SUPPORTED_REGIONS)
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = dict(
            zip(
                regions,
                pool.map(
                    lambda cc: _get(TWILIO_GUIDELINES.format(cc=cc.lower())), regions
                ),
            )
        )
    return pages


def twilio(
    pages: dict[str, str | None],
) -> tuple[dict[str, tuple[str, str, str]], list[str]]:
    regions = sorted(pages)
    table: dict[str, tuple[str, str, str]] = {}
    skipped: list[str] = []
    for cc in regions:
        parsed = _twilio_alphanumeric_table(pages[cc]) if pages[cc] else None
        if parsed is None:
            skipped.append(cc)
            continue
        name, values = parsed
        outcome, note = _twilio_classify(values)
        table[cc] = (name or cc, outcome, note)
    return table, skipped


# --- Telnyx -----------------------------------------------------------------


def _telnyx_classify(maintained: str) -> tuple[str, str]:
    value = maintained.strip()
    lower = value.lower()
    if lower == "yes":
        return "custom_ok", ""
    if lower.startswith("no"):
        return "excluded", "Telnyx changes the sender ID to ensure delivery"
    if lower == "n/a":
        return "always_number", "no Telnyx data"
    return "always_number", f"Telnyx: {value}"


def telnyx() -> tuple[dict[str, tuple[str, str, str]], list[str]]:
    page = _get(TELNYX_ARTICLE)
    if page is None:
        raise SystemExit(f"Telnyx article not found: {TELNYX_ARTICLE}")
    html_table = re.search(r"<table.*?</table>", page, re.DOTALL)
    if html_table is None:
        raise SystemExit("Telnyx article has no table")
    table: dict[str, tuple[str, str, str]] = {}
    for row in re.findall(r"<tr.*?</tr>", html_table.group(0), re.DOTALL):
        cells = [_text(c) for c in re.findall(r"<t[dh].*?</t[dh]>", row, re.DOTALL)]
        if len(cells) != 5 or not re.fullmatch(r"[A-Z]{2}", cells[0]):
            continue
        cc, name, _dial, _mcc, maintained = cells
        if cc not in phonenumbers.SUPPORTED_REGIONS:
            continue  # e.g. "AN" Netherlands Antilles: no number resolves to it
        outcome, note = _telnyx_classify(maintained)
        table[cc] = (name, outcome, note)
    skipped = sorted(set(phonenumbers.SUPPORTED_REGIONS) - set(table))
    return table, skipped


# --- Output -----------------------------------------------------------------


def render(carrier: str, table: dict[str, tuple[str, str, str]]) -> str:
    lines = [f'    "{carrier}": {{']
    hand_set = HAND_SET.get(carrier, {})
    # A hand-set region is written even when its page was not fetched.
    for cc in sorted(set(table) | set(hand_set)):
        name, outcome, note = table.get(cc, (cc, "", ""))
        if cc in hand_set:
            outcome, note = hand_set[cc]
        comment = f"  # {name}" + (f" — {note}" if note else "")
        lines.append(f'        "{cc}": "{outcome}",{comment}')
    lines.append("    },")
    return "\n".join(lines)


def twilio_reach(pages: dict[str, str | None]) -> dict[str, list[tuple[str, str]]]:
    """{"domestic": [(region, name)], "international": [...]}: the regions
    a Twilio number cannot text, per column."""
    blocked: dict[str, list[tuple[str, str]]] = {"domestic": [], "international": []}
    for cc in sorted(pages):
        page = pages[cc]
        if not page:
            continue
        domestic, international = _twilio_long_code_blocks(page)
        parsed = _twilio_alphanumeric_table(page)
        name = (parsed[0] if parsed else "") or cc
        if domestic:
            blocked["domestic"].append((cc, name))
        if international:
            blocked["international"].append((cc, name))
    return blocked


def render_reach(carrier: str, blocked: dict[str, list[tuple[str, str]]]) -> str:
    lines = [f'    "{carrier}": {{']
    for column in ("domestic", "international"):
        lines.append(f'        "{column}": frozenset(')
        lines.append("            {")
        lines.extend(
            f'                "{cc}",  # {name}' for cc, name in blocked[column]
        )
        lines.append("            }")
        lines.append("        ),")
    lines.append("    },")
    return "\n".join(lines)


# --- Prices -----------------------------------------------------------------


def twilio_prices(text: str) -> dict[str, int]:
    """{region: highest outbound price of one segment, in millionths of a
    US dollar} from Twilio's price list."""
    prices: dict[str, int] = {}
    for row in csv.DictReader(text.lstrip("\ufeff").splitlines()):
        region = row["ISO"].strip()
        if not region or "Outbound" not in row["Description"]:
            continue
        micros = int(Decimal(row["Price / msg"]) * 1_000_000)
        prices[region] = max(prices.get(region, 0), micros)
    return prices


def write_prices(today: str) -> None:
    text = _get(TWILIO_PRICES)
    prices = twilio_prices(text) if text else {}
    if len(prices) < 150:
        raise SystemExit(f"twilio price list: only {len(prices)} regions")
    PRICES_OUTPUT.write_text(
        '"""What one outbound text segment costs at most, per carrier and\n'
        "destination region. GENERATED by scripts/sender_id_corridors.py\n"
        "--prices: do not edit by hand; rerun the script.\n"
        "\n"
        f"Fetched {today} from the carrier's public price list: the highest\n"
        "network price in each ISO 3166-1 alpha-2 region, in millionths of a\n"
        'US dollar.\n"""\n'
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "PRICE_MICROS: dict[str, dict[str, int]] = {\n"
        '    "twilio": {\n'
        + "".join(f'        "{r}": {p},\n' for r, p in sorted(prices.items()))
        + "    },\n}\n"
    )
    print(f"wrote {PRICES_OUTPUT}: {len(prices)} regions", file=sys.stderr)


def main() -> int:
    today = dt.datetime.now(tz=dt.UTC).date().isoformat()
    write_prices(today)
    if "--prices" in sys.argv[1:]:
        return 0
    pages = _twilio_pages()
    carriers = {"twilio": lambda: twilio(pages), "telnyx": telnyx}
    bodies: list[str] = []
    for carrier, fetch in carriers.items():
        table, skipped = fetch()
        bodies.append(render(carrier, table))
        print(
            f"{carrier}: {len(table)} regions; left out (fall back to always_number): "
            + " ".join(skipped),
            file=sys.stderr,
        )
    OUTPUT.write_text(
        '"""Sender ID corridors per carrier. GENERATED by\n'
        "scripts/sender_id_corridors.py — do not edit by hand; rerun the script.\n"
        "\n"
        f"Fetched {today} from the carriers' own per-country documentation (see\n"
        "the script for the sources and the classification rule). Keyed by the\n"
        "carrier named in ``sender_id_sms_carrier`` and then by the ISO 3166-1\n"
        "alpha-2 region of the destination number.\n"
        '"""\n'
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "from typing import Literal\n"
        "\n"
        "CorridorOutcome = Literal[\n"
        '    "always_number", "custom_ok", "platform_default_only", "excluded"\n'
        "]\n"
        "\n"
        "CORRIDORS: dict[str, dict[str, CorridorOutcome]] = {\n"
        + "\n".join(bodies)
        + "\n}\n"
    )
    print(f"wrote {OUTPUT}", file=sys.stderr)

    reach = twilio_reach(pages)
    REACH_OUTPUT.write_text(
        '"""Destinations a carrier\'s phone number cannot text. GENERATED by\n'
        "scripts/sender_id_corridors.py — do not edit by hand; rerun the script.\n"
        "\n"
        f"Fetched {today} from the carriers' own per-country documentation (see\n"
        "the script for the sources and the rule). Keyed by the number's\n"
        "carrier, then by ``domestic`` (a number of the destination's own\n"
        "country) or ``international`` (a number with another calling code),\n"
        "holding the ISO 3166-1 alpha-2 regions it cannot text. A carrier or\n"
        "region not listed is not blocked. See ``hailhq.core.sms_reach``.\n"
        '"""\n'
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "from typing import Literal\n"
        "\n"
        'ReachKind = Literal["domestic", "international"]\n'
        "\n"
        "BLOCKED: dict[str, dict[ReachKind, frozenset[str]]] = {\n"
        + render_reach("twilio", reach)
        + "\n}\n"
    )
    print(
        f"twilio reach: {len(reach['domestic'])} domestic, "
        f"{len(reach['international'])} international blocked",
        file=sys.stderr,
    )
    print(f"wrote {REACH_OUTPUT}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
