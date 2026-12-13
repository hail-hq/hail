"""The API's handover hold covers the voicebot's pickup check."""

from hailhq.core.call_allowance import HANDOVER_PICKUP_SECONDS, HANDOVER_RING_MINUTES
from hailhq.core.call_flows import ANSWER_KEY_SECONDS, RING_SECONDS
from hailhq.voicebot.agent import HANDOVER_SETTLE_SECONDS, HANDOVER_SILENCE_SECONDS


def test_pickup_check_fits_the_held_window():
    # Both lines run during the check, before the handover limit starts.
    assert HANDOVER_SILENCE_SECONDS + HANDOVER_SETTLE_SECONDS <= HANDOVER_PICKUP_SECONDS


def test_pickup_window_fits_press_1():
    # A call flow ring waits up to ANSWER_KEY_SECONDS for the key after
    # pickup, then the line settles.
    assert ANSWER_KEY_SECONDS + HANDOVER_SETTLE_SECONDS <= HANDOVER_PICKUP_SECONDS


def test_ring_window_fits_longest_ring():
    # The held ring time covers the longest ring step and the key wait.
    assert HANDOVER_RING_MINUTES * 60 >= RING_SECONDS[1] + ANSWER_KEY_SECONDS
