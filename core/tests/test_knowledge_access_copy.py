"""The 403 detail a workspace without a knowledge base gets."""

from __future__ import annotations

import pytest
from hailhq.core.knowledge import access


def test_cloud_names_the_plans(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "quotes_enabled", lambda: True)
    detail = access.knowledge_off_detail()
    assert detail == access.KNOWLEDGE_OFF
    assert "Pro, Business and Enterprise" in detail
    assert "Usage & billing" in detail


def test_self_host_names_the_operator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "quotes_enabled", lambda: False)
    detail = access.knowledge_off_detail()
    assert detail == access.KNOWLEDGE_OFF_SELF_HOST
    assert "plan" not in detail


def test_every_detail_says_it_is_off() -> None:
    # Clients (MCP, CLI) show the API's detail as is.
    for detail in (access.KNOWLEDGE_OFF, access.KNOWLEDGE_OFF_SELF_HOST):
        assert detail.startswith("the knowledge base is not turned on")
