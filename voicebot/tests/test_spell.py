"""Long spelled numbers are read in groups."""

import pytest
from hailhq.voicebot.agent import SpeechSanitizingAgent
from hailhq.voicebot.spell import (
    MAX_HELD,
    _balanced,
    digit_groups,
    group_spelled_codes,
    group_spelled_stream,
)
from livekit.agents import Agent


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
        ("+442079460000", ["+44", "207", "946", "0000"]),
        ("+4930123456", ["+49", "301", "234", "56"]),
    ],
)
def test_an_international_number_keeps_its_country_code_apart(number, spoken):
    expected = ", ".join(f"<spell>{g}</spell>" for g in spoken)
    assert group_spelled_codes(f"<spell>{number}</spell>") == expected


def test_a_plus_code_without_a_known_country_code_is_still_grouped():
    assert group_spelled_codes("<spell>+99912345678901</spell>") == (
        "<spell>+999</spell>, <spell>123</spell>, <spell>456</spell>, "
        "<spell>789</spell>, <spell>01</spell>"
    )


def test_letters_and_spaced_codes_are_grouped_too():
    text = (
        "Call <spell>2015550134</spell>, code <spell>AB12CD</spell>, "
        "pin <spell>4821</spell>, or <spell>201 555 0134</spell>."
    )
    assert group_spelled_codes(text) == (
        "Call <spell>201</spell>, <spell>555</spell>, <spell>0134</spell>, "
        "code <spell>AB1</spell>, <spell>2CD</spell>, pin <spell>4821</spell>, "
        "or <spell>201</spell>, <spell>555</spell>, <spell>0134</spell>."
    )


@pytest.mark.parametrize(
    "code",
    ["SLEE", "AB-1234-XY", "sam.lee", "s_lee", "+1 AB", "+12"],
)
def test_short_codes_and_codes_with_other_characters_stay(code):
    text = f"<spell>{code}</spell>"
    assert group_spelled_codes(text) == text


def test_the_part_of_an_email_address_that_is_spelled_is_grouped():
    assert group_spelled_codes("<spell>slee42</spell> at northgate dot com") == (
        "<spell>sle</spell>, <spell>e42</spell> at northgate dot com"
    )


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
        "The number is <spell>201</spell>, <spell>555</spell>, " "<spell>0134</spell>."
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
        "Call <spell>201</spell>, <spell>555</spell>, <spell>0134</spell>."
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
