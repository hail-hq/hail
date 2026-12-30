"""The details a workspace gets when its knowledge base is off or full."""

from __future__ import annotations

import pytest
from hailhq.core.knowledge import access
from hailhq.core.models import OrganizationKnowledge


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


def _limits(source: str) -> OrganizationKnowledge:
    return OrganizationKnowledge(max_documents=10, source=source)


def test_plan_row_full_only_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    # A plan row already has the highest document count any plan gives.
    monkeypatch.setattr(access, "quotes_enabled", lambda: True)
    detail = access.documents_full_detail(_limits("plan"))
    assert detail.endswith("documents")
    assert "support" not in detail


def test_staff_row_full_names_who_raises_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "quotes_enabled", lambda: True)
    assert access.documents_full_detail(_limits("staff")) == (
        "the workspace holds its limit of 10 documents; Hail support can raise it"
    )
    monkeypatch.setattr(access, "quotes_enabled", lambda: False)
    detail = access.documents_full_detail(_limits("staff"))
    assert "your Hail operator" in detail
    assert "support" not in detail
