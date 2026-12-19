"""No tool takes restricted data.

Identity documents, government identifiers, carrier codes, passwords and
third-party API keys never pass through a tool call. The person enters them
in the console. A tool input whose name means one of those fails here.
"""

from __future__ import annotations

import json
import re

from hailhq.mcp import metadata

_RESTRICTED_INPUT = re.compile(
    r"api_?key|password|secret|token|otp|^code$|headers|passport|ssn|tax_id|"
    r"^ein$|birth|^documents$|^files$|^llm$|^http_tools$|attest",
    re.IGNORECASE,
)
# Words that ask for restricted data in a description.
_RESTRICTED_WORDS = re.compile(
    r"passport|driver'?s licen[cs]e|national id|social security|identity document|"
    r"api[ _]key|one-time code|verification code",
    re.IGNORECASE,
)


def _property_names(schema):
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "properties" and isinstance(value, dict):
                yield from value
            yield from _property_names(value)
    elif isinstance(schema, list):
        for item in schema:
            yield from _property_names(item)


async def test_no_tool_input_takes_restricted_data(tools_by_name) -> None:
    for name, tool in tools_by_name.items():
        bad = [
            p for p in _property_names(tool.input_schema) if _RESTRICTED_INPUT.search(p)
        ]
        assert not bad, (name, bad)


async def test_no_tool_text_asks_for_restricted_data(tools_by_name) -> None:
    for name, tool in tools_by_name.items():
        text = (tool.description or "") + json.dumps(tool.input_schema)
        found = _RESTRICTED_WORDS.search(text)
        assert not found, (name, found and found.group(0))


def test_server_instructions_ask_for_no_restricted_data() -> None:
    assert not _RESTRICTED_WORDS.search(metadata.INSTRUCTIONS)


def test_the_check_catches_a_restricted_input() -> None:
    schema = {"properties": {"llm": {"properties": {"api_key": {}}}}}
    assert [p for p in _property_names(schema) if _RESTRICTED_INPUT.search(p)] == [
        "llm",
        "api_key",
    ]


async def test_registration_results_direct_people_to_the_console(tools_by_name):
    for name in ("list_verifications", "get_verification", "cancel_verification"):
        schema = json.dumps(tools_by_name[name].output_schema)
        assert "/verifications/" not in schema
        assert "console_url" in schema
