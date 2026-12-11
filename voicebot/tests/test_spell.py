"""Long spelled numbers are read in groups."""

import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from hailhq.core import prompts
from hailhq.voicebot.agent import SpeechSanitizingAgent
from hailhq.voicebot.spell import (
    MAX_HELD,
    PLAIN_PAUSE,
    WithoutSpellTags,
    _balanced,
    digit_groups,
    group_pause,
    group_spelled_codes,
    group_spelled_stream,
    number_region,
    without_tags,
)
from livekit.agents import Agent, APIConnectionError, APIConnectOptions
from livekit.agents import tts as agents_tts
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS


@pytest.mark.parametrize(
    "digits, groups",
    [
        ("1234", ["1234"]),
        ("12345", ["123", "45"]),
        ("123456", ["123", "456"]),
        ("1234567", ["123", "4567"]),
        ("12345678", ["123", "456", "78"]),
        ("2015550134", ["201", "555", "0134"]),
        ("44207946000", ["442", "079", "460", "00"]),
    ],
)
def test_groups_of_three_with_a_last_group_of_two_to_four(digits, groups):
    assert digit_groups(digits) == groups
    assert "".join(groups) == digits


@pytest.mark.parametrize(
    "number, spoken",
    [
        ("+12015550134", ["+1", "201", "555", "0134"]),
        # Each part of the number's own format is read whole, up to five
        # digits: 20 stays one group in a London number.
        ("+442079460958", ["+44", "20", "7946", "0958"]),
        # The phone library's own example number for IN: 74104 is one part.
        ("+917410410123", ["+91", "74104", "10123"]),
        ("+4930123456", ["+49", "30", "123", "456"]),
    ],
)
def test_an_international_number_keeps_its_country_code_apart(number, spoken):
    expected = ". ".join(f"<spell>{g}</spell>" for g in spoken)
    assert group_spelled_codes(f"<spell>{number}</spell>") == expected


def test_a_plus_code_without_a_known_country_code_is_still_grouped():
    assert group_spelled_codes("<spell>+99912345678901</spell>") == (
        "<spell>+999</spell>. <spell>123</spell>. <spell>456</spell>. "
        "<spell>789</spell>. <spell>01</spell>"
    )


def test_letters_and_spaced_codes_are_grouped_too():
    text = (
        "Call <spell>2015550134</spell>, code <spell>AB12CD</spell>, "
        "pin <spell>4821</spell>, or <spell>201 555 0134</spell>."
    )
    assert group_spelled_codes(text) == (
        "Call <spell>201</spell>. <spell>555</spell>. <spell>0134</spell>, "
        "code <spell>AB1</spell>. <spell>2CD</spell>, pin <spell>4821</spell>, "
        "or <spell>201</spell>. <spell>555</spell>. <spell>0134</spell>."
    )


@pytest.mark.parametrize(
    "code",
    ["SLEE", "sam.lee", "s_lee", "+1 AB", "+12"],
)
def test_short_codes_and_codes_with_other_characters_stay(code):
    text = f"<spell>{code}</spell>"
    assert group_spelled_codes(text) == text


def test_a_dash_in_a_code_is_a_pause_not_a_word():
    assert group_spelled_codes("<spell>AB-1234-XY</spell>") == (
        "<spell>AB</spell>. <spell>1234</spell>. <spell>XY</spell>"
    )
    # A dashed phone number is read in its own groups.
    assert group_spelled_codes("<spell>201-555-0134</spell>", "US") == (
        "<spell>201</spell>. <spell>555</spell>. <spell>0134</spell>"
    )
    # A Unicode hyphen or dash from a document is a pause too.
    assert group_spelled_codes("<spell>AB\u20111234\u2013XY</spell>") == (
        "<spell>AB</spell>. <spell>1234</spell>. <spell>XY</spell>"
    )
    # The part of an email address before the at sign keeps its dash,
    # digits only too.
    for local in ("sam-lee", "12-34"):
        text = f"<spell>{local}</spell> at northgate dot com"
        assert group_spelled_codes(text) == text
    # A dashed number before a time is still a number.
    assert group_spelled_codes("<spell>12-34</spell> at 9.30") == (
        "<spell>12</spell>. <spell>34</spell> at 9.30"
    )


@pytest.mark.parametrize(
    "text",
    [
        "<spell>slee42</spell> at northgate dot com",
        "<spell>slee42</spell>@northgate.com",
        "Write to <spell>samlee2024</spell> At northgate dental dot com.",
        "Escriba a <spell>slee42</spell> arroba northgate punto com.",
        "<spell>slee42</spell>アットマークnorthgate.com",
        "<spell>slee42</spell> at <spell>nd42</spell> dot com",
    ],
)
def test_the_part_of_an_email_address_before_the_at_is_read_whole(text):
    assert group_spelled_codes(text) == text


@pytest.mark.parametrize(
    "after",
    [
        " at the front desk.",
        " at the front desk, and bring it.",
        " et votre rendez-vous est confirmé.",
        " di oggi.",
    ],
)
async def test_a_code_before_an_ordinary_at_word_is_grouped(after):
    """An at-word without a domain after it is ordinary speech."""
    grouped = "<spell>QX7</spell>. <spell>R2M</spell>" + after
    assert group_spelled_codes("<spell>QX7R2M</spell>" + after) == grouped
    parts = ["Code <spell>QX7R2M</spell>", after[:4], after[4:]]
    out = "".join(await _collect(group_spelled_stream(_chunks(*parts))))
    assert out == "Code " + grouped


def test_a_code_followed_by_other_words_is_still_grouped():
    assert group_spelled_codes("<spell>slee42</spell> attached") == (
        "<spell>sle</spell>. <spell>e42</spell> attached"
    )


@pytest.mark.parametrize(
    "digits, region, spoken",
    [
        ("02079460958", "GB", ["020", "7946", "0958"]),
        # The phone library's example number for IN, written 074104 10123:
        # the five-digit part stays whole, the six-digit one is split.
        ("07410410123", "IN", ["074", "104", "10123"]),
        # Written with spaces: the number's own parts still decide.
        ("074104 10123", "IN", ["074", "104", "10123"]),
    ],
)
def test_a_national_number_keeps_its_format_parts_whole(digits, region, spoken):
    expected = ". ".join(f"<spell>{g}</spell>" for g in spoken)
    assert group_spelled_codes(f"<spell>{digits}</spell>", region) == expected


@pytest.mark.parametrize(
    "parts",
    [
        ["Mail <spell>slee42</spell>", " at northgate dot com."],
        ["Mail <spell>slee42</spell> ", "a", "t northgate dot com."],
        ["Mail <spell>slee42</spell>", "@northgate.com."],
        ["Correo <spell>slee42</spell> arr", "oba northgate punto com."],
    ],
)
async def test_a_streamed_email_address_is_read_whole(parts):
    out = "".join(await _collect(group_spelled_stream(_chunks(*parts))))
    assert out == "".join(parts)


@pytest.mark.parametrize(
    "text, spoken",
    [
        (
            "Call <spell>2015550134</spell> at nine.",
            "Call <spell>201</spell>. <spell>555</spell>. <spell>0134</spell> at nine.",
        ),
        (
            "Call <spell>+12015550134</spell> at any time.",
            (
                "Call <spell>+1</spell>. <spell>201</spell>. <spell>555</spell>. "
                "<spell>0134</spell> at any time."
            ),
        ),
    ],
)
async def test_a_number_before_at_is_still_grouped(text, spoken):
    assert group_spelled_codes(text) == spoken
    parts = [text[: text.index(" at")], text[text.index(" at") :]]
    out = "".join(await _collect(group_spelled_stream(_chunks(*parts))))
    assert out == spoken


async def test_a_streamed_code_before_other_words_is_grouped():
    parts = ["Code <spell>slee42</spell>", " and", " more."]
    out = "".join(await _collect(group_spelled_stream(_chunks(*parts))))
    assert out == "Code <spell>sle</spell>. <spell>e42</spell> and more."


async def _chunks(*parts):
    for part in parts:
        yield part


async def _collect(stream):
    return [chunk async for chunk in stream]


@pytest.mark.parametrize(
    "parts",
    [
        ["The number is <spell>2015550134</spell>."],
        ["The number is <sp", "ell>20155", "50134</spe", "ll>."],
        ["The number is <", "spell>2015550134<", "/spell>", "."],
    ],
)
async def test_tags_split_across_chunks_are_grouped(parts):
    out = await _collect(group_spelled_stream(_chunks(*parts)))
    assert "".join(out) == (
        "The number is <spell>201</spell>. <spell>555</spell>. " "<spell>0134</spell>."
    )


async def test_plain_text_is_not_held_back():
    out = await _collect(group_spelled_stream(_chunks("Sure, ", "one moment.")))
    assert out == ["Sure, ", "one moment."]


async def test_an_unclosed_tag_does_not_stall_speech():
    long_tail = "x" * 80
    out = await _collect(group_spelled_stream(_chunks("<spell>12", long_tail)))
    # The marker of the tag that never closed is dropped.
    assert out == ["12" + long_tail]


async def test_the_agent_speaks_grouped_numbers(monkeypatch):
    seen = []

    def fake_tts_node(_agent, text, _settings):
        seen.append(text)

    monkeypatch.setattr(Agent.default, "tts_node", fake_tts_node)
    agent = SpeechSanitizingAgent(instructions="test")
    await agent.tts_node(_chunks("Call <spell>2015550134</spell>."), None)
    out = await _collect(seen[-1])
    assert "".join(out) == (
        "Call <spell>201</spell>. <spell>555</spell>. <spell>0134</spell>."
    )


async def test_the_agent_groups_numbers_for_the_calls_region(monkeypatch):
    seen = []

    def fake_tts_node(_agent, text, _settings):
        seen.append(text)

    monkeypatch.setattr(Agent.default, "tts_node", fake_tts_node)
    agent = SpeechSanitizingAgent(instructions="test", spell_region="GB")
    await agent.tts_node(_chunks("Call <spell>02079460000</spell>."), None)
    out = await _collect(seen[-1])
    assert "".join(out) == (
        "Call <spell>020</spell>. <spell>7946</spell>. <spell>0000</spell>."
    )


async def test_an_open_tag_held_too_long_goes_out_without_half_tags():
    code = "A" * (MAX_HELD + 10)
    pieces = ["Your code is <spell>", *code, "</sp", "ell> thanks."]

    async def source():
        for piece in pieces:
            yield piece

    out = "".join([text async for text in group_spelled_stream(source())])
    assert out == f"Your code is {code} thanks."


async def test_a_reply_that_ends_inside_a_tag_drops_the_marker():
    out = await _collect(group_spelled_stream(_chunks("Code <spell>", "AB12")))
    assert "".join(out) == "Code AB12"


def test_unpaired_tag_markers_are_dropped():
    assert (
        _balanced(
            "Code <spell>AB12 and <spell>2015550134</spell>.</spell> Done <spell>X"
        )
        == "Code AB12 and <spell>2015550134</spell>. Done X"
    )


async def test_an_unclosed_tag_before_a_closed_one_is_not_spoken():
    out = await _collect(
        group_spelled_stream(
            _chunks(
                "Your code is <spell>AB12 and the number is ", "<spell>4821</spell>."
            )
        )
    )
    assert "".join(out) == "Your code is AB12 and the number is <spell>4821</spell>."


async def test_a_close_tag_split_after_a_long_held_tag_is_not_spoken():
    code = "A" * (MAX_HELD + 5)
    out = await _collect(
        group_spelled_stream(_chunks(f"Code <spell>{code}</spe", "ll> done."))
    )
    assert "".join(out) == f"Code {code} done."


@pytest.mark.parametrize(
    "digits, region, spoken",
    [
        # A North American number with its leading 1, in any call.
        ("12015550134", None, ["1", "201", "555", "0134"]),
        ("12015550134", "GB", ["1", "201", "555", "0134"]),
        # A national number in the call's region, in its own groups.
        ("02079460000", "GB", ["020", "7946", "0000"]),
        ("2015550134", "US", ["201", "555", "0134"]),
        # Not a valid number there: groups of three.
        ("02079460000", None, ["020", "794", "600", "00"]),
        ("10000000000", None, ["100", "000", "000", "00"]),
    ],
)
def test_a_phone_number_without_a_plus_is_read_in_its_own_groups(
    digits, region, spoken
):
    expected = ". ".join(f"<spell>{g}</spell>" for g in spoken)
    assert group_spelled_codes(f"<spell>{digits}</spell>", region) == expected


def test_the_region_comes_from_the_first_number_that_has_one():
    assert number_region(None, "anonymous", "+442079460000") == "GB"
    assert number_region("+12015550134") == "US"
    assert number_region(None, "") is None


class _Recorder:
    """A voice's stream that records what it is given."""

    def __init__(self):
        self.pushed: list[str] = []
        self.calls: list[str] = []

    def push_text(self, text):
        self.pushed.append(text)

    def flush(self):
        self.calls.append("flush")

    def end_input(self):
        self.calls.append("end")


def _voice(stream=None):
    voice = Mock()
    voice.label = "elevenlabs"
    voice.num_channels = 1
    voice.sample_rate = 24000
    voice.capabilities = SimpleNamespace(streaming=True, aligned_transcript=False)
    # No pause mark of its own, like ElevenLabs.
    voice.markup.convert.side_effect = lambda text: text
    voice.stream.return_value = stream
    return voice


@pytest.mark.parametrize(
    "text, spoken",
    [
        # Grouped digits, letters and mixed codes: one character at a time,
        # a comma between groups for a voice with no pause mark.
        (
            "Call <spell>201</spell>. <spell>555</spell>. <spell>0134</spell>.",
            "Call 2 0 1, 5 5 5, 0 1 3 4.",
        ),
        ("Code <spell>AB1</spell>. <spell>2CD</spell>.", "Code A B 1, 2 C D."),
        ("Pin <spell>4821</spell>.", "Pin 4 8 2 1."),
        # The spelled part of an email address.
        (
            "<spell>slee42</spell> at northgate dental dot com",
            "s l e e 4 2 at northgate dental dot com",
        ),
        # A country code keeps its plus.
        ("<spell>+44</spell>. <spell>207</spell>", "+4 4, 2 0 7"),
        # Other characters are part of what is said: only the markers go.
        ("<spell>sam.lee</spell> and <spell>AB-12</spell>", "sam.lee and A B, 1 2"),
        (
            "<spell>sam-lee</spell> at northgate dot com",
            "s a m - l e e at northgate dot com",
        ),
        ("Done <spell>X", "Done X"),
    ],
)
def test_a_voice_without_spell_tags_gets_codes_one_character_at_a_time(text, spoken):
    assert without_tags(group_spelled_codes(text)) == spoken


def test_a_voice_without_spell_tags_streams_the_codes_and_pauses_only():
    stream = _Recorder()
    voice = WithoutSpellTags(_voice(stream))
    out = voice.stream()
    out.push_text("Call <spell>201</spell>. <sp")
    out.push_text("ell>555</spell>. <spell>0134</spell>. <")
    out.flush()
    out.push_text("Thanks.")
    out.end_input()
    assert "".join(stream.pushed) == "Call 2 0 1, 5 5 5, 0 1 3 4. <Thanks."
    assert not any("spell" in text for text in stream.pushed)
    assert stream.calls == ["flush", "end"]
    assert voice.label == "elevenlabs"


class _Speaker(agents_tts.TTS):
    """A voice that speaks one silent frame, or fails, and records its text."""

    def __init__(self, label, *, fails=False):
        super().__init__(
            capabilities=agents_tts.TTSCapabilities(streaming=False),
            sample_rate=24000,
            num_channels=1,
        )
        self._label = label
        self.fails = fails
        self.heard: list[str] = []

    def synthesize(self, text, *, conn_options=DEFAULT_API_CONNECT_OPTIONS):
        self.heard.append(text)
        return _Speech(tts=self, input_text=text, conn_options=conn_options)


class _Speech(agents_tts.ChunkedStream):
    async def _run(self, output_emitter):
        if self._tts.fails:
            raise APIConnectionError("down")
        output_emitter.initialize(
            request_id="r", sample_rate=24000, num_channels=1, mime_type="audio/pcm"
        )
        output_emitter.push(b"\0\0" * 240)


async def test_a_backup_voice_gets_the_text_without_spell_tags():
    """Cartesia reads the tags; when it fails mid-call, the backup voice in
    the same chain gets the same reply without them."""
    cartesia = _Speaker("cartesia", fails=True)
    backup = _Speaker("elevenlabs")
    chain = agents_tts.FallbackAdapter(
        [cartesia, WithoutSpellTags(backup)], max_retry_per_tts=0
    )
    text = "Call <spell>201</spell>. <spell>555</spell>. <spell>0134</spell>."
    async with chain.synthesize(
        text, conn_options=APIConnectOptions(max_retry=0, timeout=5)
    ) as speech:
        frames = [audio async for audio in speech]
    assert frames
    # Its recovery check after the failure gets the same text.
    assert cartesia.heard and set(cartesia.heard) == {text}
    assert backup.heard == ["Call 2 0 1, 5 5 5, 0 1 3 4."]
    await chain.aclose()


async def test_a_newer_tag_keeps_its_close_after_a_long_tag_was_let_go():
    code = "A" * (MAX_HELD + 5)
    out = await _collect(
        group_spelled_stream(
            _chunks(f"Code <spell>{code}", " and pin <spell>4821</spell>.")
        )
    )
    assert "".join(out) == f"Code {code} and pin <spell>4821</spell>."


async def test_a_voice_without_spell_tags_passes_on_errors_and_metrics():
    """The session listens on the wrapper: a failing voice with no backup
    must still reach it, or the agent stays silent on the line."""
    speaker = _Speaker("elevenlabs")
    voice = WithoutSpellTags(speaker)
    errors, metrics = [], []
    voice.on("error", errors.append)
    voice.on("metrics_collected", metrics.append)
    speaker.emit("error", "boom")
    speaker.emit("metrics_collected", "m")
    assert errors == ["boom"] and metrics == ["m"]
    await voice.aclose()
    speaker.emit("error", "after close")
    speaker.emit("metrics_collected", "after close")
    assert errors == ["boom"] and metrics == ["m"]


def test_a_code_read_slower_keeps_one_group_per_sentence():
    """Asked to slow down, the agent writes one group of two characters per
    sentence (core prompts, Output rules). Grouping leaves those groups
    alone, and voices that ignore the tags get a pause between them, never a
    full stop after a digit. The prompt's own example is checked first."""
    rules = prompts.build_voice_instructions(None, None)
    example = re.search(
        r"each in its own tag, like ((?:<spell>\w+</spell>\. )+)", rules
    ).group(1)
    for slow in (
        example.strip(),
        (
            "<spell>+1</spell>. <spell>20</spell>. <spell>15</spell>. <spell>55</spell>. "
            "<spell>01</spell>. <spell>34</spell>."
        ),
        "<spell>QX</spell>. <spell>7R</spell>. <spell>2M9</spell>.",
        "<spell>SL</spell>. <spell>EE</spell>. <spell>42</spell>.",
    ):
        assert group_spelled_codes(slow, "US") == slow
        spoken = without_tags(slow)
        assert spoken.count(",") == slow.count("</spell>") - 1
        assert spoken.count(".") == 1 and spoken.endswith(".")


@pytest.mark.parametrize(
    "text, tagged, spoken",
    [
        (
            "The number is <spell>2015550134</spell>.",
            (
                "The number is <spell>201</spell>. <spell>555</spell>. "
                "<spell>0134</spell>."
            ),
            "The number is 2 0 1, 5 5 5, 0 1 3 4.",
        ),
        (
            "Is it <spell>+12015550134</spell>?",
            (
                "Is it <spell>+1</spell>. <spell>201</spell>. <spell>555</spell>. "
                "<spell>0134</spell>?"
            ),
            "Is it +1, 2 0 1, 5 5 5, 0 1 3 4?",
        ),
        (
            "Code <spell>QX7R2M</spell>!",
            "Code <spell>QX7</spell>. <spell>R2M</spell>!",
            "Code Q X 7, R 2 M!",
        ),
        (
            "Call <spell>2015550134</spell>, then ask for Sam Lee.",
            (
                "Call <spell>201</spell>. <spell>555</spell>. <spell>0134</spell>, "
                "then ask for Sam Lee."
            ),
            "Call 2 0 1, 5 5 5, 0 1 3 4, then ask for Sam Lee.",
        ),
    ],
)
def test_groups_end_with_a_full_stop_and_the_sentence_keeps_its_mark(
    text, tagged, spoken
):
    """A full stop between groups for Cartesia, which reads the tags, and a
    pause for the others: the mark after the code is the sentence's own,
    never doubled."""
    assert group_spelled_codes(text) == tagged
    assert without_tags(tagged) == spoken
    assert ".." not in tagged and ".." not in spoken


async def test_a_streamed_code_split_mid_tag_gets_full_stops():
    parts = ("Call <spe", "ll>20155", "50134</sp", "ell>. Thanks.")
    out = "".join(await _collect(group_spelled_stream(_chunks(*parts))))
    assert out == (
        "Call <spell>201</spell>. <spell>555</spell>. <spell>0134</spell>. Thanks."
    )


def test_each_voice_gets_its_own_pause_between_groups():
    """LiveKit writes its break markup in each voice's syntax; a voice with
    none gets a comma. Never a full stop: a voice reading plain text said
    "6. 9" as "six point nine" on a test call."""
    from livekit.plugins import elevenlabs, google, xai

    gemini = google.beta.GeminiTTS(
        model="gemini-3.8-flash-tts", api_key="test", vertexai=False
    )
    assert group_pause(gemini) == " <short pause> "
    assert group_pause(xai.TTS(api_key="test")) == " [pause] "
    assert group_pause(elevenlabs.TTS(api_key="test")) == PLAIN_PAUSE


@pytest.mark.parametrize("pause", [PLAIN_PAUSE, " <short pause> ", " [pause] "])
@pytest.mark.parametrize(
    "text",
    [
        "The number I have is <spell>+44 20 7946 0958</spell>. Is that right?",
        "Your code is <spell>2015550134</spell>.",
        "<spell>20</spell>. <spell>15</spell>. <spell>55</spell>. <spell>013</spell>.",
        "Code <spell>QX7R2M</spell> and then <spell>SL</spell>. <spell>42</spell>.",
    ],
)
def test_a_voice_without_tags_never_gets_a_full_stop_between_groups(text, pause):
    tagged = group_spelled_codes(text, "GB")
    for spoken in (
        without_tags(tagged, pause),
        _streamed(tagged, pause, size=1),
        _streamed(tagged, pause, size=7),
    ):
        # One spelled character, a full stop, the next one: "6. 9".
        assert not re.search(r"\b\w\. +\+?\w\b", spoken), spoken
        assert spoken.count(pause.strip()) == tagged.count("</spell>. <spell>")


def _streamed(text, pause, *, size):
    stream = _Recorder()
    voice = _voice(stream)
    voice.markup.convert.side_effect = lambda marker: pause.strip()
    out = WithoutSpellTags(voice).stream()
    for start in range(0, len(text), size):
        out.push_text(text[start : start + size])
    out.end_input()
    return "".join(stream.pushed)
