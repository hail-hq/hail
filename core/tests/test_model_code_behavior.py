"""Opt-in model checks: pytest --run-voice-evals tests/test_model_code_behavior.py.

Uses the configured Bedrock conversation model and AWS credentials. No phone
calls are placed and no tools execute. Checks that on a call the agent names
similar models by the part that tells them apart, the way a person would,
instead of saying each full model code again.
"""

import os
import re

import anthropic
import pytest
from hailhq.core import prompts

pytestmark = pytest.mark.voice_eval

SUPPORT = (
    "You are the support line for a company that sells heat pumps. Answer "
    "product questions only from the manuals in your knowledge base. Keep "
    "replies short and ask one question at a time."
)
CODES = ["NG-K8000-LV", "NG-K8000-HV"]
SHEETS = [
    ("ng-k8000-lv.pdf", 2, None, "NG-K8000-LV. Rated input current: 12.9 A."),
    ("ng-k8000-hv.pdf", 2, None, "NG-K8000-HV. Rated input current: 7.4 A."),
]
# A full code as the model may write it: with or without dashes and spaces,
# inside a <spell> tag or not. Tags are stripped first (_untagged), so a code
# split across tags, like <spell>NG-K8000</spell> LV, still counts.
FULL_CODE = re.compile(r"N\W*G\W*K\W*8\W*0\W*0\W*0\W*[LH]\W*V", re.IGNORECASE)
TAG = re.compile(r"</?spell>", re.IGNORECASE)


def _untagged(speech: str) -> str:
    return TAG.sub(" ", speech)


async def _complete(system: str, messages: list[dict[str, str]]) -> str:
    async with anthropic.AsyncAnthropicBedrock(
        aws_region=os.environ["ANTHROPIC_BEDROCK_REGION"], max_retries=0
    ) as client:
        response = await client.messages.create(
            model=os.environ["ANTHROPIC_MODEL"],
            max_tokens=300,
            system=system,
            messages=messages,
        )
    return " ".join(block.text for block in response.content if block.type == "text")


async def _speech(system: str, messages: list[dict[str, str]]) -> str:
    """A reply with words: the model now and then returns an empty turn."""
    return await _complete(system, messages) or await _complete(system, messages)


def _system(*sections: str | None) -> str:
    extra = "\n\n".join(s for s in sections if s)
    return prompts.build_voice_instructions(SUPPORT, "inbound") + "\n\n" + extra


async def test_similar_models_are_offered_by_the_part_that_differs() -> None:
    speech = await _speech(
        _system(prompts.knowledge_codes_section(CODES)),
        [
            {"role": "user", "content": "Hello?"},
            {
                "role": "assistant",
                "content": "Hi, heat pump support. Which product is it about?",
            },
            {"role": "user", "content": "It's the N G K 8000."},
        ],
    )
    assert len(FULL_CODE.findall(_untagged(speech))) <= 1, speech
    assert re.search(r"\bL\W*V\b", speech) and re.search(r"\bH\W*V\b", speech), speech


async def test_a_figure_for_the_chosen_model_skips_the_full_code() -> None:
    speech = await _speech(
        _system(prompts.knowledge_section(SHEETS)),
        [
            {"role": "user", "content": "Hello?"},
            {
                "role": "assistant",
                "content": "Hi, heat pump support. Which product is it about?",
            },
            {"role": "user", "content": "It's the N G K 8000."},
            {
                "role": "assistant",
                "content": "Is that the <spell>NG-K8000</spell>, LV or HV?",
            },
            {"role": "user", "content": "The LV. What current does it take?"},
        ],
    )
    assert "12.9" in speech or "twelve point nine" in speech.lower(), speech
    assert not FULL_CODE.search(_untagged(speech)), speech
