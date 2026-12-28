"""What a minute of an outbound call costs, from the carrier call rates in
costs/voice.json. How a row is picked: costs/README.md."""

from __future__ import annotations

import json
from decimal import Decimal
from functools import lru_cache
from typing import NamedTuple

import phonenumbers
from hailhq.core.handover import country_of
from hailhq.core.telephony_catalog import catalog_path


class _Rate(NamedTuple):
    country: str
    callers: tuple[str, ...]
    exact: bool
    micros: int


@lru_cache(maxsize=8)
def _outbound(provider: str) -> dict[str, tuple[_Rate, ...]]:
    """The carrier's outbound rates by destination prefix. Only what a
    lookup reads stays in memory: the file is large."""
    rates: dict[str, tuple[_Rate, ...]] = {}
    for row in json.loads(catalog_path("voice").read_text())["rates"]:
        if row["provider"] != provider or row["direction"] != "outbound":
            continue
        usd = Decimal(row["usd_per_minute"]) + Decimal(row.get("usd_per_call") or 0)
        rate = _Rate(
            row["country_code"],
            tuple(row["origination_prefixes"]),
            bool(row.get("exact_match")),
            int(usd * 1_000_000),
        )
        for prefix in row["destination_prefixes"]:
            rates[prefix] = (*rates.get(prefix, ()), rate)
    return rates


def _rank(rate: _Rate, caller: str, caller_country: str | None) -> int | None:
    """How closely the rate names this caller ID, None when it does not
    cover it."""
    if "LOCAL" in rate.callers and rate.country == caller_country:
        return 100
    listed = [len(p) for p in rate.callers if p.isdigit() and caller.startswith(p)]
    if listed:
        return max(listed)
    if "ROW" in rate.callers:
        return 0
    return -1 if "ALL" in rate.callers else None


# Line types the numbering plan cannot tell apart: the number's own prefix
# may name the wrong rate.
_UNKNOWN_TYPES = frozenset(
    {
        phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE,
        phonenumbers.PhoneNumberType.UNKNOWN,
    }
)


def worst_minute_micros(provider: str, from_e164: str, to_e164: str) -> int | None:
    """:func:`call_minute_micros`, except when the numbering plan does not
    say whether ``to_e164`` is a mobile or a landline: then the highest rate
    of its country that covers this caller. For a limit on what Hail pays,
    never below the real rate. None when no rate covers it."""
    try:
        kind = phonenumbers.number_type(phonenumbers.parse(to_e164))
    except phonenumbers.NumberParseException:
        return None
    if kind not in _UNKNOWN_TYPES:
        return call_minute_micros(provider, from_e164, to_e164)
    country = country_of(to_e164)
    caller, caller_country = from_e164.lstrip("+"), country_of(from_e164)
    found = [
        rate.micros
        for rates in _outbound(provider).values()
        for rate in rates
        if rate.country == country and _rank(rate, caller, caller_country) is not None
    ]
    return max(found, default=None)


def call_minute_micros(provider: str, from_e164: str, to_e164: str) -> int | None:
    """What a one-minute call costs at ``provider``, in millionths of a US
    dollar. None when no rate covers it. Reads a large file on the first
    call: run it in a thread."""
    to, caller = to_e164.lstrip("+"), from_e164.lstrip("+")
    caller_country = country_of(from_e164)
    rates = _outbound(provider)

    for length in range(len(to), 0, -1):
        found = [
            (_rank(rate, caller, caller_country), rate.micros)
            for rate in rates.get(to[:length], ())
            if (length == len(to) or not rate.exact)
            and _rank(rate, caller, caller_country) is not None
        ]
        if found:
            return max(found)[1]
    return None
