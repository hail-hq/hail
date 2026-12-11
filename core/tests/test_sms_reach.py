"""Which destinations a number can text (hailhq.core.sms_reach)."""

from __future__ import annotations

import phonenumbers
import pytest
from hailhq.core.sms_failures import sms_failure_message, sms_failure_reason
from hailhq.core.sms_number_reach import BLOCKED
from hailhq.core.sms_reach import (
    destination_label,
    number_can_text,
    unreachable_message,
)


def _mobile(region: str) -> str:
    example = phonenumbers.example_number_for_type(
        region, phonenumbers.PhoneNumberType.MOBILE
    )
    return phonenumbers.format_number(example, phonenumbers.PhoneNumberFormat.E164)


@pytest.mark.parametrize(
    ("provider", "number_country", "to_region", "expected"),
    [
        # A number of another calling code, by the destination's own rule.
        ("twilio", "US", "AT", False),
        ("twilio", "US", "CZ", False),
        ("twilio", "US", "BE", True),
        ("twilio", "US", "SE", True),
        ("twilio", "GB", "DE", True),
        # A local number, by the destination's domestic rule.
        ("twilio", "AT", "AT", True),
        ("twilio", "LU", "LU", False),
        # Same calling code, another country: no documented rule, allowed.
        ("twilio", "CA", "US", True),
        ("twilio", "US", "CA", True),
        # A carrier with no published per-country table: never blocked.
        ("telnyx", "US", "AT", True),
    ],
)
def test_number_can_text(provider, number_country, to_region, expected) -> None:
    assert number_can_text(provider, number_country, _mobile(to_region)) is expected


def test_unparseable_destination_is_not_blocked() -> None:
    assert number_can_text("twilio", "US", "+999") is True


def test_blocked_regions_are_real_regions() -> None:
    for columns in BLOCKED.values():
        for regions in columns.values():
            assert regions <= phonenumbers.SUPPORTED_REGIONS


def test_unreachable_message_names_foreign_numbers_when_only_they_can_text() -> None:
    """Local numbers cannot text Luxembourg, foreign ones can: the refusal
    says to send from another country, not to contact support."""
    msg = unreachable_message(_mobile("LU"))
    assert "another country" in msg
    assert "Contact support" not in msg


def test_destination_label() -> None:
    assert destination_label(_mobile("AT")) == "+43 numbers (Austria)"
    assert destination_label("+999") == "+999"


@pytest.mark.parametrize(
    ("provider", "code", "reason"),
    [
        ("twilio", "21612", "sender_cannot_reach_destination"),
        ("twilio", "21408", "destination_country_not_enabled"),
        ("twilio", "30041", "destination_requires_registered_sender"),
        ("telnyx", "40301", "sender_cannot_reach_destination"),
        ("telnyx", "40309", "destination_country_not_enabled"),
        # Codes of one carrier mean nothing at another.
        ("telnyx", "21612", None),
        # Codes that are not about routing keep error_code alone.
        ("twilio", "30006", None),
        ("twilio", None, None),
    ],
)
def test_failure_reason(provider, code, reason) -> None:
    assert sms_failure_reason(provider, code) == reason
    message = sms_failure_message(provider, code)
    assert (message is None) is (reason is None)
    if message is not None:
        # Customer-facing: never names a carrier.
        assert "twilio" not in message.lower()
        assert "telnyx" not in message.lower()
