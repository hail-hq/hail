"""Pytest plugin: opt-in model checks, and what they share.

Tests marked ``voice_eval`` call the configured Bedrock conversation model
(billed, no phone calls) and are skipped unless pytest runs with
``--run-voice-evals``. hailhq-core registers this module as a ``pytest11``
entry point, so every package's test run (core, voicebot) has the flag.
"""

import os

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-voice-evals",
        action="store_true",
        help="Run billed Bedrock voice behavior evaluations (no phone calls)",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "voice_eval: opt-in live voice model evaluation")


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--run-voice-evals"):
        return
    skip = pytest.mark.skip(reason="Use --run-voice-evals to run billed model checks")
    for item in items:
        if item.get_closest_marker("voice_eval"):
            item.add_marker(skip)


async def keys_pressed(system: str, menu: str) -> str:
    """The digits the model keys in (send_dtmf) as its reply to ``menu``,
    and what it says, after a "|"."""
    # Imported here: pytest loads this plugin in every package's test run,
    # so loading it must not import Hail's settings or the Anthropic SDK.
    import anthropic
    from hailhq.core.agent_tools import send_dtmf
    from hailhq.core.providers.llm.thinking import call_thinking

    model = os.environ["ANTHROPIC_MODEL"]
    extra = {}
    if (thinking := call_thinking(model)) is not None:
        extra["thinking"] = thinking
    async with anthropic.AsyncAnthropicBedrock(
        aws_region=os.environ["ANTHROPIC_BEDROCK_REGION"], max_retries=0
    ) as client:
        response = await client.messages.create(
            model=model,
            max_tokens=1500,
            system=system,
            messages=[{"role": "user", "content": menu}],
            tools=[
                {
                    "name": send_dtmf.SPEC.name,
                    "description": send_dtmf.SPEC.description,
                    "input_schema": send_dtmf.SPEC.parameters,
                }
            ],
            **extra,
        )
    keyed = "".join(
        str(block.input.get("digits", ""))
        for block in response.content
        if block.type == "tool_use"
    )
    said = " ".join(b.text for b in response.content if b.type == "text")
    return f"{keyed}|{said}"
