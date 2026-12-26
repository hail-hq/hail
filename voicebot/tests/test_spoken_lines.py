"""Fixed lines the voicebot speaks in the call's language."""

import pytest
from hailhq.core.languages import SUPPORTED_LANGUAGES
from hailhq.voicebot.agent import (
    SOFT_CAP_END_REASON,
    soft_cap_announce_and_hangup,
)
from hailhq.voicebot.answer_check import prompt_text
from hailhq.voicebot.spoken_lines import SPOKEN_LINES, say_caller, spoken_lines

from .test_agent import CALL_ID, FakeBridgeSession, FakeJobContext


def test_every_supported_language_has_every_line():
    assert SPOKEN_LINES.keys() == SUPPORTED_LANGUAGES.keys()
    for lines in SPOKEN_LINES.values():
        for name, line in lines._asdict().items():
            assert line
            if name == "phone_check_code":
                # The code, said twice; nothing else to fill in.
                assert line.count("{code}") == 2
                assert "{" not in line.format(code="1 2 3 4 5 6")
            elif name == "answer_check_prompt":
                # The caller, said once; the key is the digit 1.
                assert line.count("{caller}") == 1
                said = line.format(caller=lines.hidden_caller)
                assert "{" not in said
                assert "1" in said
            else:
                assert "{" not in line


def test_unknown_language_is_english():
    for language in (None, "xx", {"bad": "shape"}):
        assert spoken_lines(language) == SPOKEN_LINES["en"]


async def test_soft_cap_speaks_call_language():
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    await soft_cap_announce_and_hangup(
        ctx,  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        CALL_ID,
        delay_seconds=0,
        language="fr",
    )
    assert session.said == [SPOKEN_LINES["fr"].soft_cap]
    assert ctx.shutdown_calls == [SOFT_CAP_END_REASON]


async def test_soft_cap_speaks_the_language_the_call_followed():
    """The caller moved the call into German: the goodbye is in German,
    the language the agent's voice speaks now."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    await soft_cap_announce_and_hangup(
        ctx,  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        CALL_ID,
        delay_seconds=0,
        language="en",
        current_language=lambda: "de",
    )
    assert session.said == [SPOKEN_LINES["de"].soft_cap]


def test_phone_check_code_line_reads_the_code_twice():
    line = SPOKEN_LINES["en"].phone_check_code
    assert line == "Your Hail code is {code}. Again: {code}. Goodbye."
    for lines in SPOKEN_LINES.values():
        said = lines.phone_check_code.format(code="4 8 2 9 1 3")
        assert said.count("4 8 2 9 1 3") == 2


def test_answer_check_lines_in_english():
    lines = SPOKEN_LINES["en"]
    assert lines.answer_check_prompt == "Call from {caller}. Press 1 to take it."
    assert lines.hidden_caller == "a hidden number"
    assert lines.recording_notice == "This call is recorded."


def test_say_caller_spaces_digits():
    assert say_caller("+15555550100", SPOKEN_LINES["en"]) == "1 5 5 5 5 5 5 0 1 0 0"


@pytest.mark.parametrize(
    "caller", [None, "", "anonymous", "sip:201@pbx", "1234567", "\u0662\u0660\u0661"]
)
@pytest.mark.parametrize("language", ["en", "fr", "ja"])
def test_say_caller_hidden(caller, language):
    lines = SPOKEN_LINES[language]
    assert say_caller(caller, lines) == lines.hidden_caller


@pytest.mark.parametrize("language", ["en", "fr", "ja"])
def test_say_caller_extension_says_its_digits(language):
    """A colleague on the phone system calls from an extension: the prompt
    says the extension, not a hidden number."""
    lines = SPOKEN_LINES[language]
    assert say_caller("201", lines, pbx=True) == "2 0 1"


@pytest.mark.parametrize("language", ["en", "fr", "ja"])
def test_say_caller_short_code_on_a_carrier_call_is_hidden(language):
    lines = SPOKEN_LINES[language]
    assert say_caller("201", lines) == lines.hidden_caller


def test_answer_check_prompt_names_an_extension_caller():
    prompt, _ = prompt_text("201", "en", recording=False, pbx=True)
    assert prompt == "Call from 2 0 1. Press 1 to take it."
    prompt, _ = prompt_text("201", "en", recording=False)
    assert prompt == "Call from a hidden number. Press 1 to take it."
