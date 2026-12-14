"""The API's handover hold covers the voicebot's pickup check."""

from hailhq.core.call_allowance import HANDOVER_PICKUP_SECONDS, HANDOVER_RING_MINUTES
from hailhq.core.call_flows import ANSWER_WAIT_SECONDS, RING_SECONDS
from hailhq.core.call_limits import HANDOVER_PICKUP_CHECK_SECONDS
from hailhq.voicebot.agent import HANDOVER_SETTLE_SECONDS, HANDOVER_SILENCE_SECONDS


def test_pickup_check_fits_the_held_window():
    # Both lines run during the check, before the handover limit starts.
    assert HANDOVER_SILENCE_SECONDS + HANDOVER_SETTLE_SECONDS <= HANDOVER_PICKUP_SECONDS


def test_pickup_window_fits_press_1():
    # A call flow ring waits up to ANSWER_WAIT_SECONDS after pickup (the
    # prompt, then the time to press), then the line settles.
    assert ANSWER_WAIT_SECONDS + HANDOVER_SETTLE_SECONDS <= HANDOVER_PICKUP_SECONDS


def test_ring_window_fits_longest_ring():
    # The held ring time covers the longest ring step and the key wait.
    assert HANDOVER_RING_MINUTES * 60 >= RING_SECONDS[1] + ANSWER_WAIT_SECONDS


def test_caller_line_reserves_the_longest_pickup_check():
    # The caller's native limit keeps room for either pickup check.
    assert HANDOVER_PICKUP_CHECK_SECONDS >= ANSWER_WAIT_SECONDS
    assert HANDOVER_PICKUP_CHECK_SECONDS >= HANDOVER_SILENCE_SECONDS
