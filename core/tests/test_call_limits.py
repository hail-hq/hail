"""Call time limits: native backstop sizing and the soft-end timing rule."""

import pytest
from hailhq.core.call_limits import (
    EXTEND_MAX_TOTAL_SECONDS,
    HANDOVER_PICKUP_CHECK_SECONDS,
    HANDOVER_SETTLE_SECONDS,
    SOFT_END_LEAD_SECONDS,
    duration_words,
    handover_call_backstop,
    outbound_call_backstop,
    soft_end_lead_seconds,
)


@pytest.mark.parametrize(
    "agent,handover,expected",
    [
        # The native timer cannot grow after the dial: it holds every
        # minute extend_call (on every call) may add.
        (300, 0, 410 + EXTEND_MAX_TOTAL_SECONDS),
        (
            300,
            1800,
            410
            + EXTEND_MAX_TOTAL_SECONDS
            + 1800
            + int(HANDOVER_PICKUP_CHECK_SECONDS + HANDOVER_SETTLE_SECONDS),
        ),
        (900, 0, 1010 + EXTEND_MAX_TOTAL_SECONDS),
        (0, 1800, None),
        (None, 0, None),
    ],
)
def test_outbound_backstop_reserves_the_extension(agent, handover, expected):
    assert outbound_call_backstop(agent, handover) == expected


def test_handover_backstop_is_not_extended():
    # A handover leg is never extended: extend_call refuses after an answer.
    assert handover_call_backstop(1800) == 1885
    assert handover_call_backstop(0) is None
    # A call flow ring step: 60 s of ringing plus the 10 s key window.
    assert handover_call_backstop(1800, 70) == 1925


@pytest.mark.parametrize(
    "limit,left,expected",
    [
        (900, None, SOFT_END_LEAD_SECONDS),
        (480, None, 120),
        (300, None, 75),
        (60, None, 15),
        # Re-armed after an extension with 3 minutes left: half of that.
        (1200, 180, 90),
        (1200, 600, 120),
    ],
)
def test_soft_end_lead(limit, left, expected):
    assert soft_end_lead_seconds(limit, left) == expected


@pytest.mark.parametrize(
    "seconds,words",
    [(45, "45 seconds"), (60, "1 minute"), (89, "1 minute"), (130, "2 minutes")],
)
def test_duration_words(seconds, words):
    assert duration_words(seconds) == words
