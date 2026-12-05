"""The session's longest end-of-turn wait."""

from hailhq.voicebot.pipeline import MAX_TURN_WAIT_SECONDS, turn_handling
from livekit.agents import AgentSession


def test_session_waits_at_most_the_short_limit_for_an_unsure_turn_end():
    session = AgentSession(turn_handling=turn_handling("vad"))

    assert session.options.endpointing["max_delay"] == MAX_TURN_WAIT_SECONDS
    assert MAX_TURN_WAIT_SECONDS <= 1.0


def test_min_wait_and_one_word_interruption_are_kept():
    session = AgentSession(turn_handling=turn_handling("vad"))

    assert session.options.endpointing["min_delay"] <= MAX_TURN_WAIT_SECONDS
    assert session.options.interruption["min_words"] == 1
