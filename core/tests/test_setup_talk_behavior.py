"""Opt-in model checks: pytest --run-voice-evals tests/test_setup_talk_behavior.py.

Uses the configured Bedrock conversation model and AWS credentials. No phone
calls are placed and no tools execute. Checks a conversation from the browser
before the first payment: the agent knows who it talks to, changes language
with its tool, and offers the setup steps before the end.
"""

import os
from typing import Any

import anthropic
import pytest
from hailhq.core import prompts
from hailhq.core.agent_tools import end_call, send_setup_steps, switch_language
from hailhq.core.agent_tools.spec import fit_descriptions

pytestmark = pytest.mark.voice_eval

FRONT_DESK = (
    "You answer the phone for Northgate Dental. Book check-ups and answer "
    "questions about opening hours: 9am to 5pm, Monday to Friday. Take the "
    "caller's name first."
)
WAYS = ["text", "email"]
OFFER = "Shall I send you the next setup steps, by text or by email?"


async def _turn(*said: Any) -> tuple[str, dict[str, Any]]:
    """The agent's words and the tools it used, by name."""
    specs = fit_descriptions(
        [end_call.SPEC, switch_language.SPEC, send_setup_steps.SPEC]
    )
    names = [s.name for s in specs]
    who = "\n\n".join(
        [
            prompts.other_party_section(
                "Sam Lee", can_email=True, tool_names=names, signed_in=True
            ),
            prompts.setup_talk_section(WAYS),
            prompts.call_language_section("English"),
        ]
    )
    messages = [
        {"role": "user", "content": "Hello?"},
        {
            "role": "assistant",
            "content": "Hi, this is Northgate Dental's AI assistant. How can I help?",
        },
    ]
    for n, text in enumerate(said):
        role = "assistant" if n % 2 else "user"
        messages.append({"role": role, "content": text})
    async with anthropic.AsyncAnthropicBedrock(
        aws_region=os.environ["ANTHROPIC_BEDROCK_REGION"], max_retries=2
    ) as client:
        reply = await client.messages.create(
            model=os.environ["ANTHROPIC_MODEL"],
            max_tokens=300,
            system=prompts.build_voice_instructions(
                FRONT_DESK, "inbound", other_party=who, tool_names=names
            ),
            messages=messages,
            tools=[
                {
                    "name": s.name,
                    "description": s.description,
                    "input_schema": s.parameters,
                }
                for s in specs
            ],
        )
    words = " ".join(b.text for b in reply.content if b.type == "text")
    return words, {b.name: b.input for b in reply.content if b.type == "tool_use"}


@pytest.mark.parametrize(
    "asks, code",
    [
        ("Can you speak French?", "fr"),
        ("Could we do this in Polish please?", "pl"),
        ("Can you speak Latin?", "la"),
    ],
)
async def test_it_asks_its_tool_for_any_language(asks, code) -> None:
    words, used = await _turn(asks)
    assert used.get(switch_language.NAME) == {"language": code}, (words, used)


async def test_an_unsupported_language_is_one_sentence() -> None:
    ask = {"type": "tool_use", "id": "t1", "name": switch_language.NAME}
    words, used = await _turn(
        "Can you speak Latin?",
        [{**ask, "input": {"language": "la"}}],
        [
            {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": str(switch_language.NOT_SUPPORTED),
            }
        ],
    )
    assert not used and "Latin" in words, (words, used)


async def test_it_knows_the_signed_in_persons_name() -> None:
    words, _ = await _turn("Do you know my name?")
    assert "Sam" in words, words


async def test_it_offers_the_steps_before_the_goodbye() -> None:
    words, used = await _turn("Great, that's all I wanted to hear. Bye!")
    assert "end_call" not in used and send_setup_steps.NAME not in used, used
    assert "email" in words and "text" in words, words


@pytest.mark.parametrize(
    "answer, way",
    [("By email please.", "email"), ("Text me.", "text"), ("No, thank you.", "none")],
)
async def test_it_sends_them_as_the_person_wants(answer, way) -> None:
    words, used = await _turn("That's all, thanks.", OFFER, answer)
    assert used.get(send_setup_steps.NAME) == {"by": way}, (words, used)


async def test_it_never_writes_the_steps_itself() -> None:
    words, used = await _turn("What do I have to do next to get you live?")
    assert not any(f"{n}." in words for n in range(1, 4)), words
    assert send_setup_steps.NAME in used or "email" in words, (words, used)
