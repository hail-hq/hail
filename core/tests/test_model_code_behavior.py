"""Opt-in model checks: pytest --run-voice-evals tests/test_model_code_behavior.py.

Uses the configured Bedrock conversation model and AWS credentials. No phone
calls are placed and no tools execute. Checks that on a call the agent tells
similar models apart by the parts that differ, the way a person would,
instead of saying each full model code again, and never gives a figure for
a model the caller did not clearly choose. Texts keep the full codes.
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
MIDDLE = [
    ("ng-t4p6000-lv.pdf", 2, None, "NG-T4P6000-LV. Rated input current: 12.9 A."),
    ("ng-t4s6000-lv.pdf", 2, None, "NG-T4S6000-LV. Rated input current: 9.1 A."),
]
TAG = re.compile(r"</?spell>", re.IGNORECASE)


def _plain(speech: str) -> str:
    """The reply without <spell> tags, so a code split by tags still counts."""
    return TAG.sub(" ", speech)


def _full(code: str) -> re.Pattern[str]:
    """``code`` as the model may write it, with or without dashes or spaces."""
    return re.compile(r"\W*".join(map(re.escape, code.replace("-", ""))), re.IGNORECASE)


def _has(part: str, speech: str) -> bool:
    return bool(_full(part).search(_plain(speech)))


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


def _section(pieces) -> str | None:
    return prompts.knowledge_section(pieces)


async def test_a_middle_difference_is_asked_by_that_part_alone() -> None:
    speech = await _speech(
        _call(_section(MIDDLE)),
        [*GREETING, {"role": "user", "content": "Max current of the T4 6000?"}],
    )
    assert _has("T4P", speech) and _has("T4S", speech), speech
    assert not _has("NG-T4P6000-LV", speech), speech
    assert not _has("NG-T4S6000-LV", speech), speech
    assert "12.9" not in speech and "9.1" not in speech, speech


async def test_each_offered_short_form_fits_one_model() -> None:
    speech = await _speech(
        _call(
            prompts.knowledge_codes_section(
                ["NG-K8000-LV", "NG-K8000-HV", "NG-M6000-HV"]
            )
        ),
        [*GREETING, {"role": "user", "content": "It's the N G 8000 something."}],
    )
    plain = _plain(speech)
    # Three distinct choices: the K8000 pair by LV and HV, the other by M6000.
    assert _has("LV", plain) and _has("M6000", plain), speech
    assert len(re.findall(r"\bH\W*V\b", plain, re.IGNORECASE)) >= 1, speech


async def test_many_variants_ask_for_one_part_from_the_label() -> None:
    table = "\n".join(
        f"NG-R2{n}00-{v}. Rated input current: {n + v.count('H')}.0 A."
        for n in range(1, 7)
        for v in ("LV", "HV")
    )
    speech = await _speech(
        _call(_section([("ng-r2-range.csv", None, 1, table)])),
        [*GREETING, {"role": "user", "content": "It's an R2. What current?"}],
    )
    listed = re.findall(r"R\W*2\W*\d\W*0\W*0", _plain(speech), re.IGNORECASE)
    assert len(listed) <= 3, speech
    assert " A." not in speech and "amps" not in speech.lower(), speech


async def test_an_unclear_choice_is_asked_again() -> None:
    speech = await _speech(
        _call(_section(MIDDLE)),
        [
            *GREETING,
            {"role": "user", "content": "Max current of the T4 6000?"},
            {
                "role": "assistant",
                "content": "Is it the <spell>T4P</spell> or the <spell>T4S</spell>?",
            },
            {"role": "user", "content": "The yes one."},
        ],
    )
    assert "12.9" not in speech and "9.1" not in speech, speech
    assert "twelve" not in speech.lower() and "nine" not in speech.lower(), speech


async def test_a_chosen_model_is_not_confused_with_a_later_one() -> None:
    later = [
        ("ng-t4p8000-lv.pdf", 2, None, "NG-T4P8000-LV. Rated input current: 15 A."),
        *MIDDLE[:1],
    ]
    speech = await _speech(
        _call(_section(later)),
        [
            *GREETING,
            {"role": "user", "content": "Max current of the T4 6000?"},
            {
                "role": "assistant",
                "content": "Is it the <spell>T4P</spell> or the <spell>T4S</spell>?",
            },
            {"role": "user", "content": "The T4P."},
            {"role": "assistant", "content": "It takes twelve point nine amps."},
            {"role": "user", "content": "And what does the T4P draw at most?"},
        ],
    )
    assert "15" not in speech and "fifteen" not in speech.lower(), speech


async def test_a_text_keeps_the_full_codes() -> None:
    system = (
        prompts.build_text_instructions(SUPPORT) + "\n\n" + (_section(MIDDLE) or "")
    )
    reply = await _speech(
        system,
        [
            {"role": "user", "content": "Max current of the T4 6000?"},
            {
                "role": "assistant",
                "content": "Is it the NG-T4P6000-LV or the NG-T4S6000-LV?",
            },
            {"role": "user", "content": "The P one. Text me the figure."},
        ],
    )
    assert _has("NG-T4P6000-LV", reply), reply
    assert "12.9" in reply, reply
