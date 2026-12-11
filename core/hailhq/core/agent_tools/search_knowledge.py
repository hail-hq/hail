"""search_knowledge — search the business's documents again, in the agent's
own words. read_only tier.

Every call turn, text and email already gets the passages found for the
latest messages (``hailhq.voicebot.knowledge``). When they do not answer (a
misheard code, a question asked another way), the model calls this tool
with several variations of the question at once. The voicebot gives the
tool its search (``ToolContext.search_knowledge``) only when the agent and
its workspace use the knowledge base, so no other conversation has it. The
search, its limits and the closest product codes live there.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from hailhq.core.agent_tools.spec import Refusal, ToolContext, ToolSpec
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["MAX_QUERIES", "MAX_QUERY_CHARS", "SPEC", "with_search"]

# Variations in one call: each is one search.
MAX_QUERIES = 4
MAX_QUERY_CHARS = 300

_UNAVAILABLE = Refusal("The business's documents cannot be searched right now.")
_NO_QUERY = Refusal("I need something to search for.")


def queries_from(args: dict[str, Any]) -> list[str]:
    """The distinct, non-blank queries of a tool call, cut to the limits."""
    raw = args.get("queries")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    seen: dict[str, str] = {}
    for item in raw:
        query = " ".join(str(item).split())[:MAX_QUERY_CHARS]
        if query and query.casefold() not in seen:
            seen[query.casefold()] = query
    return list(seen.values())[:MAX_QUERIES]


async def _is_available(organization_id: uuid.UUID, session: AsyncSession) -> bool:
    # Never asked: the tool is on every conversation whose context has the
    # search (``needs``), and the voicebot sets it only for an agent that
    # uses the knowledge base.
    return True


async def _execute(ctx: ToolContext, args: dict[str, Any]) -> str:
    if ctx.search_knowledge is None:
        return _UNAVAILABLE
    queries = queries_from(args)
    if not queries:
        return _NO_QUERY
    return await ctx.search_knowledge(queries)


SPEC = ToolSpec(
    name="search_knowledge",
    description=(
        "Search the business's documents (manuals, data sheets, price lists, "
        "policies). Use it when the passages you were given do not answer, "
        "or a product, code or name was not found. Pass up to "
        f"{MAX_QUERIES} variations of the question in queries: numbers as "
        "digits and as words, codes with and without spaces or dashes, "
        "letters that may have been misheard, and the question in other "
        "words. Returns the passages found and the closest product codes."
    ),
    parameters={
        "type": "object",
        "properties": {
            "queries": {
                "type": "array",
                "items": {"type": "string", "maxLength": MAX_QUERY_CHARS},
                "minItems": 1,
                "maxItems": MAX_QUERIES,
                "description": "Variations of the question, each searched.",
            }
        },
        "required": ["queries"],
        "additionalProperties": False,
    },
    risk_tier="read_only",
    is_available=_is_available,
    execute=_execute,
    on_every_call=True,
    needs=frozenset({"search_knowledge"}),
)


def with_search(search: Callable[[list[str]], Awaitable[str]]) -> ToolSpec:
    """The tool bound to ``search``, for a run whose context is built
    elsewhere (an email reply): the same search that found the reply's
    first passages answers the tool."""

    async def execute(ctx: ToolContext, args: dict[str, Any]) -> str:
        return await _execute(replace(ctx, search_knowledge=search), args)

    return replace(SPEC, execute=execute, needs=frozenset())
