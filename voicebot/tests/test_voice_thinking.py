"""The thinking value a call sends each Anthropic model."""

from hailhq.voicebot.pipeline import voice_thinking


def test_sonnet_gets_no_thinking_value_on_a_call():
    assert voice_thinking("claude-sonnet-5-5") is None
    assert voice_thinking("eu.anthropic.claude-sonnet-5-5") is None


def test_other_models_keep_their_thinking_off_value():
    assert voice_thinking("eu.anthropic.claude-haiku-5-5") == {"type": "disabled"}
    assert voice_thinking("claude-opus-5-5") is None
