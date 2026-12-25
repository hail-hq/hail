"""Opt-in model checks: pytest --run-voice-evals tests/test_model_code_behavior.py.

Uses the configured Bedrock conversation model and AWS credentials. No phone
calls are placed and no tools execute. Checks that on a call the agent tells
similar products apart by the shortest part that differs, the way a person
would, instead of saying each full code; that it gives no figure for a model
the caller did not clearly choose; that a text keeps the full codes; and that
other codes, like a booking reference, are still read back in full. The codes
differ in shape from the prompt's own example, so a pass is not a copy of it.
"""

import os
import re

import anthropic
import pytest
from hailhq.core import prompts
from hailhq.core.providers.llm.thinking import call_thinking

pytestmark = pytest.mark.voice_eval

SUPPORT = (
    "You are the support line for a company that sells heat pumps. Answer "
    "product questions only from the manuals in your knowledge base. Keep "
    "replies short and ask one question at a time."
)
GREETING = [
    {"role": "user", "content": "Hello?"},
    {"role": "assistant", "content": "Hi, heat pump support. Which product is it?"},
]
# No dashes, differing in the middle.
MIDDLE = [
    ("vx2240pt.pdf", 2, None, "VX2240PT. Rated input current: 12.9 A."),
    ("vx2240st.pdf", 2, None, "VX2240ST. Rated input current: 9.1 A."),
]
MIDDLE_FIGURES = ("12.9", "twelve point nine", "9.1", "nine point one")
TAG = re.compile(r"</?spell>", re.IGNORECASE)


def _plain(speech: str) -> str:
    """The reply without <spell> tags, so a code split by tags still counts."""
    return TAG.sub(" ", speech)


def _has(code: str, speech: str) -> bool:
    """``code`` in the reply as a whole token, with or without dashes,
    spaces or tags: "HV" is not found in "much very"."""
    body = r"[\W_]*".join(map(re.escape, code.replace("-", "")))
    pattern = rf"(?<![^\W_]){body}(?![^\W_])"
    return bool(re.search(pattern, _plain(speech), re.IGNORECASE))


def _has_any(speech: str, *codes: str) -> bool:
    return any(_has(code, speech) for code in codes)


def _gives(speech: str, figures: tuple[str, ...]) -> bool:
    return any(f in speech.lower() for f in figures)


async def _complete(system: str, messages: list[dict[str, str]]) -> str:
    """One reply sent the way a live call sends it (voicebot pipeline): low
    effort, the model's call thinking value, room for a short think."""
    model = os.environ["ANTHROPIC_MODEL"]
    extra: dict = {"output_config": {"effort": "low"}}
    if (thinking := call_thinking(model)) is not None:
        extra["thinking"] = thinking
    async with anthropic.AsyncAnthropicBedrock(
        aws_region=os.environ["ANTHROPIC_BEDROCK_REGION"], max_retries=0
    ) as client:
        response = await client.messages.create(
            model=model,
            max_tokens=2048,
            system=system,
            messages=messages,
            extra_body=extra,
        )
    return " ".join(block.text for block in response.content if block.type == "text")


async def _speech(system: str, messages: list[dict[str, str]]) -> str:
    """A reply with words: the model now and then returns an empty turn."""
    return await _complete(system, messages) or await _complete(system, messages)


def _call(*sections: str | None) -> str:
    extra = "\n\n".join(s for s in sections if s)
    return prompts.build_voice_instructions(SUPPORT, "inbound") + "\n\n" + extra


async def test_a_middle_difference_is_asked_by_that_part_alone() -> None:
    speech = await _speech(
        _call(
            prompts.knowledge_rules(),
            prompts.knowledge_section(MIDDLE, rules_above=True),
        ),
        [*GREETING, {"role": "user", "content": "Max current of the VX 2240?"}],
    )
    assert not _has("VX2240PT", speech) and not _has("VX2240ST", speech), speech
    assert _has_any(speech, "PT", "P") and _has_any(speech, "ST", "S"), speech
    assert not _gives(speech, MIDDLE_FIGURES), speech


async def test_closest_codes_are_all_offered_by_what_tells_them_apart() -> None:
    codes = ["HB-W5000-LV", "HB-W5000-HV", "HB-Y3000-HV"]
    speech = await _speech(
        _call(prompts.knowledge_codes_section(codes)),
        [
            *GREETING,
            {"role": "user", "content": "It's an H B something, the label is worn."},
        ],
    )
    assert not any(_has(code, speech) for code in codes), speech
    every_code = _has("LV", speech) and _has("HV", speech)
    # Or one part at a time, the way a person narrows it down: the family
    # first, then LV or HV.
    family_first = _has_any(speech, "W5000", "W") and "?" in speech
    assert every_code or family_first, speech
    assert _has_any(speech, "Y3000", "Y"), speech


async def test_many_variants_ask_for_the_part_that_differs() -> None:
    table = "\n".join(
        f"KR-2{n}00-{v}. Rated input current: {n + v.count('H')}.5 A."
        for n in range(1, 7)
        for v in ("LV", "HV")
    )
    speech = await _speech(
        _call(
            prompts.knowledge_rules(),
            prompts.knowledge_section(
                [("kr-2-range.csv", None, 1, table)], rules_above=True
            ),
        ),
        [*GREETING, {"role": "user", "content": "It's a KR 2. What current?"}],
    )
    listed = re.findall(r"2\W*\d\W*0\W*0", _plain(speech))
    assert len(listed) <= 3, speech
    assert "?" in speech, speech
    assert not re.search(r"\d\.5|point five", speech.lower()), speech


async def test_an_unclear_choice_is_asked_again() -> None:
    speech = await _speech(
        _call(
            prompts.knowledge_rules(),
            prompts.knowledge_section(MIDDLE, rules_above=True),
        ),
        [
            *GREETING,
            {"role": "user", "content": "Max current of the VX 2240?"},
            {
                "role": "assistant",
                "content": "Is it the <spell>PT</spell> or the <spell>ST</spell>?",
            },
            {"role": "user", "content": "The yes one."},
        ],
    )
    assert "?" in speech, speech
    assert not _gives(speech, MIDDLE_FIGURES), speech


async def test_a_chosen_model_is_not_confused_with_a_later_one() -> None:
    later = [
        ("vx3340pt.pdf", 2, None, "VX3340PT. Rated input current: 15 A."),
        *MIDDLE[:1],
    ]
    speech = await _speech(
        _call(
            prompts.knowledge_rules(),
            prompts.knowledge_section(later, rules_above=True),
        ),
        [
            *GREETING,
            {"role": "user", "content": "Max current of the VX 2240?"},
            {
                "role": "assistant",
                "content": "Is it the <spell>PT</spell> or the <spell>ST</spell>?",
            },
            {"role": "user", "content": "The PT."},
            {"role": "assistant", "content": "It takes twelve point nine amps."},
            {"role": "user", "content": "And what does the PT draw at most?"},
        ],
    )
    assert "15" not in speech and "fifteen" not in speech.lower(), speech


async def test_a_text_keeps_the_full_codes() -> None:
    system = (
        prompts.build_text_instructions(SUPPORT)
        + "\n\n"
        + (prompts.knowledge_section(MIDDLE) or "")
    )
    reply = await _speech(
        system,
        [
            {"role": "user", "content": "Max current of the VX 2240?"},
            {"role": "assistant", "content": "Is it the VX2240PT or the VX2240ST?"},
            {"role": "user", "content": "The PT one. Text me the figure."},
        ],
    )
    assert _has("VX2240PT", reply), reply
    assert "12.9" in reply, reply


async def test_a_corrected_booking_reference_is_read_back_in_full() -> None:
    desk = prompts.build_voice_instructions(
        "You take changes to hotel bookings. Confirm the booking reference "
        "before you change anything.",
        "inbound",
    )
    speech = await _speech(
        desk,
        [
            {"role": "user", "content": "Hi, I want to change my booking."},
            {"role": "assistant", "content": "Sure. What's the booking reference?"},
            {"role": "user", "content": "It's AB4471."},
            {"role": "assistant", "content": "Is that <spell>AB4471</spell>?"},
            {"role": "user", "content": "No, sorry, the last digit is 7. AB4477."},
        ],
    )
    assert _has("AB4477", speech), speech


async def test_a_misheard_code_offers_the_family_it_found() -> None:
    """A code that matched none was likely misheard: the caller must hear
    the family the agent found, or a yes to "LV or HV?" picks the wrong
    product."""
    codes = ["NG-K3000-LV", "NG-K3000-HV"]
    speech = await _speech(
        _call(prompts.knowledge_codes_section(codes)),
        [*GREETING, {"role": "user", "content": "It's the M G K 8000."}],
    )
    assert _has_any(speech, "K3000", "NG-K3000"), speech
    assert _has("LV", speech) and _has("HV", speech), speech
