"""What a SIP final response says about a dial that was not answered."""

from __future__ import annotations

# SIP final responses that mean the person is there but declined / busy, and
# the ones that mean nobody picked up. Anything else is a failed dial.
SIP_BUSY = frozenset({486, 600, 603})
SIP_NO_ANSWER = frozenset({408, 480, 487})


def sip_outcome(code: int | None) -> str:
    if code in SIP_BUSY:
        return "busy"
    if code in SIP_NO_ANSWER:
        return "no_answer"
    return "failed"
