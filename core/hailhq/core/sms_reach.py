"""Which destinations a workspace phone number can text.

A carrier delivers a text only for some pairs of sender number and
destination: a number of one country may not text another, and in some
countries a local number cannot text a local phone. The rules per carrier
are in :mod:`hailhq.core.sms_number_reach`, generated from the carriers'
own per-country documentation by scripts/sender_id_corridors.py.

- Same country as the destination: blocked when the destination's
  ``domestic`` set lists it.
- Another calling code: blocked when its ``international`` set lists it.
- Same calling code, another country (a US number texting Canada): never
  blocked here; the carriers document no rule for it.

A carrier with no table, a destination that does not parse, or a region
not listed is never blocked: a send that works today keeps working.

Every place that picks or checks the number a text leaves from uses this
module, so a text is refused before the carrier is called when no number
can reach the destination.
"""

from __future__ import annotations

import phonenumbers
from hailhq.core import telephony_catalog
from hailhq.core.models import PhoneNumber
from hailhq.core.number_offers import PROVIDERS
from hailhq.core.sms_number_reach import BLOCKED
from phonenumbers import geocoder
from sqlalchemy import ColumnElement, and_, or_, true

__all__ = [
    "can_text_clause",
    "destination_label",
    "number_can_text",
    "texting_number_sold",
    "unreachable_message",
]


def _destination(to_e164: str) -> tuple[str, int] | None:
    """(ISO region, calling code) of ``to_e164``, or None when it does not
    parse to one region."""
    try:
        parsed = phonenumbers.parse(to_e164)
    except phonenumbers.NumberParseException:
        return None
    region = phonenumbers.region_code_for_number(parsed)
    if not region or region == phonenumbers.UNKNOWN_REGION:
        return None
    return region, parsed.country_code


def number_can_text(provider: str, number_country: str, to_e164: str) -> bool:
    """True unless ``provider``'s rules say a number of ``number_country``
    cannot text ``to_e164``."""
    dest = _destination(to_e164)
    blocked = BLOCKED.get(provider)
    if dest is None or blocked is None:
        return True
    region, calling_code = dest
    if number_country == region:
        return region not in blocked["domestic"]
    if phonenumbers.country_code_for_region(number_country) == calling_code:
        return True
    return region not in blocked["international"]


def can_text_clause(to_e164: str) -> ColumnElement[bool]:
    """SQL filter on :class:`PhoneNumber`: the numbers that
    :func:`number_can_text` allows to text ``to_e164``."""
    dest = _destination(to_e164)
    if dest is None:
        return true()
    region, calling_code = dest
    same_code = phonenumbers.COUNTRY_CODE_TO_REGION_CODE.get(calling_code, ())
    allowed = [PhoneNumber.provider.not_in(list(BLOCKED))]
    for provider, blocked in BLOCKED.items():
        reach = [
            and_(
                PhoneNumber.country_code.in_(same_code),
                PhoneNumber.country_code != region,
            )
        ]
        if region not in blocked["domestic"]:
            reach.append(PhoneNumber.country_code == region)
        if region not in blocked["international"]:
            reach.append(PhoneNumber.country_code.not_in(same_code))
        allowed.append(and_(PhoneNumber.provider == provider, or_(*reach)))
    return or_(*allowed)


def destination_label(to_e164: str) -> str:
    """``+66 numbers (Thailand)``: the destination's calling code and
    country, for messages. The number itself when it does not parse."""
    dest = _destination(to_e164)
    if dest is None:
        return to_e164
    region, calling_code = dest
    name = geocoder.country_name_for_number(phonenumbers.parse(to_e164), "en")
    return f"+{calling_code} numbers ({name or region})"


def texting_number_sold(to_e164: str) -> bool:
    """True when Hail sells a number in the destination's own country that
    can text and that :func:`number_can_text` lets text ``to_e164``."""
    dest = _destination(to_e164)
    if dest is None:
        return False
    region = dest[0]
    for provider in PROVIDERS:
        if not number_can_text(provider, region, to_e164):
            continue
        for row in telephony_catalog.rows(region, provider):
            caps = telephony_catalog.capabilities(region, row["number_type"], provider)
            if caps is not None and caps["sms"]:
                return True
    return False


def _only_foreign_numbers_text(to_e164: str) -> bool:
    """True when a carrier's table blocks local numbers from texting
    ``to_e164`` but lets numbers of another calling code text it."""
    dest = _destination(to_e164)
    if dest is None:
        return False
    region = dest[0]
    return any(
        region in blocked["domestic"] and region not in blocked["international"]
        for blocked in BLOCKED.values()
    )


def unreachable_message(to_e164: str) -> str:
    """The refusal when the workspace has text numbers but none can text
    ``to_e164``. Names the next step that exists: a local number with
    texting when Hail sells one, a number of another country when local
    numbers cannot text there but foreign ones can, else support."""
    label = destination_label(to_e164)
    msg = f"No number in this workspace can text {label}."
    if texting_number_sold(to_e164):
        return f"{msg} Get a local number with texting there, then send again."
    if _only_foreign_numbers_text(to_e164):
        return (
            f"{msg} Send from a number with texting in another country, "
            "or get one, then send again."
        )
    return f"{msg} Contact support to text {label}."
