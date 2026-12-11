"""The search_knowledge agent tool: its arguments and its refusals."""

from __future__ import annotations

import uuid

from hailhq.core.agent_tools.search_knowledge import (
    MAX_QUERIES,
    MAX_QUERY_CHARS,
    SPEC,
    queries_from,
)
from hailhq.core.agent_tools.spec import Refusal, ToolContext


def context(search=None) -> ToolContext:
    return ToolContext(
        call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        api=None,
        hangup=None,
        send_dtmf=None,
        search_knowledge=search,
    )


def test_queries_are_cleaned_and_capped() -> None:
    raw = ["  NG K4000 LV ", "ng  k4000 lv", "", "x" * 999, "a", "b", "c"]
    queries = queries_from({"queries": raw})
    assert queries[0] == "NG K4000 LV"
    assert len(queries) == MAX_QUERIES
    assert all(len(q) <= MAX_QUERY_CHARS for q in queries)
    assert queries_from({"queries": "one"}) == ["one"]
    assert queries_from({}) == []


async def test_execute_passes_the_queries_to_the_search() -> None:
    seen = []

    async def search(queries: list[str]) -> str:
        seen.append(queries)
        return "passages"

    out = await SPEC.execute(context(search), {"queries": ["a b", "A  B", "c"]})
    assert out == "passages"
    assert seen == [["a b", "c"]]


async def test_refuses_without_search_or_queries() -> None:
    assert isinstance(await SPEC.execute(context(), {"queries": ["x"]}), Refusal)

    async def search(queries: list[str]) -> str:
        raise AssertionError("not called")

    assert isinstance(await SPEC.execute(context(search), {"queries": [" "]}), Refusal)
