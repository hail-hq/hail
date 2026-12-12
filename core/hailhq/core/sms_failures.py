"""Public text-failure wording. Never expose carrier error text or names.

A carrier error code on a text (``Sms.error_code``) maps to a stable
``failure_reason`` and a ``failure_message`` with the next step, per
carrier. Codes come from each carrier's full published error list:

- Twilio: https://www.twilio.com/docs/api/errors
- Telnyx: https://developers.telnyx.com/docs/messaging/messages/error-codes

Only codes that mean the carrier cannot route a text between this sender
and this destination are mapped. Any other code keeps ``error_code`` alone.
"""

from __future__ import annotations

from typing import Literal

__all__ = ["SmsFailureReason", "sms_failure_message", "sms_failure_reason"]

SmsFailureReason = Literal[
    "sender_cannot_reach_destination",
    "destination_requires_registered_sender",
    "destination_country_not_enabled",
]

_REASONS: dict[str, dict[str, SmsFailureReason]] = {
    "twilio": {
        # The To and From pair cannot be sent.
        "21612": "sender_cannot_reach_destination",
        # A short code cannot text another country.
        "21659": "sender_cannot_reach_destination",
        # The pair cannot be sent in the carrier's Ireland region.
        "21662": "sender_cannot_reach_destination",
        # The numeric sender is not set up on the destination's networks.
        "30024": "sender_cannot_reach_destination",
        # The destination accepts only a pre-registered sender ID.
        "30018": "destination_requires_registered_sender",
        "30040": "destination_requires_registered_sender",
        "30041": "destination_requires_registered_sender",
        "30042": "destination_requires_registered_sender",
        # Texts to the destination's region are turned off on the account.
        "21408": "destination_country_not_enabled",
    },
    "telnyx": {
        # Cannot send between these number types.
        "40301": "sender_cannot_reach_destination",
        "40319": "sender_cannot_reach_destination",
        # The destination country is not on the messaging profile.
        "40309": "destination_country_not_enabled",
        "40331": "destination_country_not_enabled",
    },
}

_MESSAGES: dict[SmsFailureReason, str] = {
    "sender_cannot_reach_destination": (
        "This number cannot text phones in that country. "
        "Send from a local number there, or contact support."
    ),
    "destination_requires_registered_sender": (
        "Texts to this country need a registered sender name. Contact support."
    ),
    "destination_country_not_enabled": (
        "Texts to this country cannot be sent right now. Contact support."
    ),
}


def sms_failure_reason(
    provider: str, error_code: str | None
) -> SmsFailureReason | None:
    if error_code is None:
        return None
    return _REASONS.get(provider, {}).get(error_code)


def sms_failure_message(provider: str, error_code: str | None) -> str | None:
    reason = sms_failure_reason(provider, error_code)
    return _MESSAGES[reason] if reason is not None else None
