"""One reply from the model, with tool rounds. Shared by the text and email
workers: each brings its own LLM, tools, and tool runner."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from hailhq.core.agent_tools.spec import ToolSpec
from hailhq.core.schemas import HTTP_TOOL_TIMEOUT_MAX
from livekit.agents.llm import (
    ChatContext,
    FunctionCall,
    FunctionCallOutput,
    FunctionToolCall,
)

logger = logging.getLogger("hailhq.voicebot.chat_loop")

# Per model call. One reply may make MAX_TOOL_ROUNDS of them.
LLM_TIMEOUT_SECONDS = 30.0
# Model calls per reply. The last one may not call a tool, so it writes text.
MAX_TOOL_ROUNDS = 3
# Extra time per reply for the agent's HTTP tools (each waits up to 10 s).
HTTP_TOOL_BUDGET_SECONDS = 30.0
NO_TOOL_TIME = "There is no time left to call that tool for this reply."
# What the model reads when a tool call fails or names a tool it does not have.
TOOL_APOLOGY = "Sorry, the earlier messages could not be read."

# What the model reads for a tool call past the reply's work limit.
NO_WORK_LEFT = (
    "Not run: this reply has used all its reading time. Answer now with what "
    "you have, and say what you did not check or do."
)

ToolRunner = Callable[[FunctionToolCall], Awaitable[tuple[str, bool]]]


class HttpToolTime:
    """The HTTP tool time one reply has left. A call starts only while a
    whole timeout still fits, so the tools never use more than
    ``HTTP_TOOL_BUDGET_SECONDS`` and the reply's own time limit holds."""

    def __init__(self, seconds: float = HTTP_TOOL_BUDGET_SECONDS) -> None:
        self.left = seconds

    async def run(
        self,
        spec: ToolSpec | None,
        run: Callable[[], Awaitable[tuple[str, bool]]],
    ) -> tuple[str, bool]:
        if spec is None or spec.risk_tier != "customer_api":
            return await run()
        if self.left < HTTP_TOOL_TIMEOUT_MAX:
            return NO_TOOL_TIME, True
        started = time.monotonic()
        try:
            return await run()
        finally:
            self.left -= time.monotonic() - started


def tool_args(call: FunctionToolCall) -> dict[str, Any]:
    """The call's arguments. Malformed ones are no arguments."""
    try:
        args = json.loads(call.arguments or "{}")
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


def chat_context(messages: list[dict[str, Any]]) -> ChatContext:
    ctx = ChatContext.empty()
    for m in messages:
        ctx.add_message(role=m["role"], content=m["content"])
    return ctx


async def run_chat(
    llm: Any,
    messages: list[dict[str, Any]],
    tools: list[Any],
    run_tool: ToolRunner,
    *,
    max_rounds: int,
    log_label: str,
    has_room: Callable[[list[FunctionToolCall]], bool] | None = None,
    runs_when_full: Callable[[FunctionToolCall], bool] = lambda _call: False,
) -> str:
    """The model's text over the chat. Each tool result goes back into the chat
    and the model is asked again, for at most ``max_rounds`` model calls. The
    asked tools run in order while ``has_room`` says they fit together. Of the
    rest, only those that ``runs_when_full`` allows run, and the next call must
    write the text. Closes ``llm``: plugin LLMs own an HTTP client each, and one
    is built per reply."""
    chat_ctx = chat_context(messages)
    text = ""
    full = False
    try:
        for round_no in range(1, max_rounds + 1):
            last = full or round_no == max_rounds
            parts: list[str] = []
            calls: list[FunctionToolCall] = []
            # Providers reject tool_choice when there are no tools.
            options = (
                {"tools": tools, "tool_choice": "none" if last else "auto"}
                if tools
                else {}
            )
            async with llm.chat(chat_ctx=chat_ctx, **options) as stream:
                async for chunk in stream:
                    delta = getattr(chunk, "delta", None)
                    if delta is None:
                        continue
                    if delta.content:
                        parts.append(delta.content)
                    calls.extend(delta.tool_calls or [])
            # Text beside a tool call ("let me check") is not the reply.
            text = "".join(parts).strip()
            if last and calls and not text:
                # The model ignored tool_choice="none"; retry, do not skip.
                raise RuntimeError("model made a tool call on the last round")
            if not calls or last:
                break
            # Decided before any of them runs, so the reads that fit are done
            # even when the model asks for more at once than the limit allows.
            fitting: list[FunctionToolCall] = []
            runs: list[bool] = []
            for call in calls:
                fits = has_room is None or has_room([*fitting, call])
                if fits:
                    fitting.append(call)
                runs.append(fits or runs_when_full(call))
            full = len(fitting) < len(calls)
            for call, allowed in zip(calls, runs):
                output, is_error = (
                    await run_tool(call) if allowed else (NO_WORK_LEFT, True)
                )
                logger.info(
                    "%s agent tool round=%d error=%s",
                    log_label,
                    round_no,
                    is_error,
                )
                chat_ctx.insert(
                    FunctionCall(
                        call_id=call.call_id,
                        name=call.name,
                        arguments=call.arguments,
                        extra=call.extra or {},
                    )
                )
                chat_ctx.insert(
                    FunctionCallOutput(
                        call_id=call.call_id,
                        name=call.name,
                        output=output,
                        is_error=is_error,
                    )
                )
    finally:
        await llm.aclose()
    return text
