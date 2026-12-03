"""Which base URLs count as OpenAI's own API."""

from __future__ import annotations

import pytest
from hailhq.core.providers.llm.openai_api import is_openai_api


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://api.openai.com/v1", True),
        ("https://api.openai.com/v1/", True),
        ("https://API.OpenAI.com/v1", True),
        ("https://api.openai.com./v1", True),
        ("https://eu.api.openai.com/v1", True),
        ("https://eu.api.openai.com./v1", True),
        # Gateways and look-alike hosts stay on Chat Completions.
        ("http://api.openai.com/v1", False),
        ("https://api.openai.com.example/v1", False),
        ("https://notapi.openai.com/v1", False),
        ("https://oai.gateway.example/v1", False),
        ("https://compatible.example/v1", False),
        ("not a url", False),
        ("", False),
    ],
)
def test_is_openai_api(base_url: str, expected: bool) -> None:
    assert is_openai_api(base_url) is expected
