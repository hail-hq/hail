"""Fixed lines the voicebot speaks in the call's language."""

from hailhq.core.languages import SUPPORTED_LANGUAGES
from hailhq.voicebot.agent import (
    SOFT_CAP_END_REASON,
    soft_cap_announce_and_hangup,
)
from hailhq.voicebot.spoken_lines import SPOKEN_LINES, spoken_lines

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


def test_phone_check_code_line_reads_the_code_twice():
    line = SPOKEN_LINES["en"].phone_check_code
    assert line == "Your Hail code is {code}. Again: {code}. Goodbye."
    for lines in SPOKEN_LINES.values():
        said = lines.phone_check_code.format(code="4 8 2 9 1 3")
        assert said.count("4 8 2 9 1 3") == 2
