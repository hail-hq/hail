"""One tool-only classification call shared by the pickup and menu checks."""

from __future__ import annotations

import asyncio
import json
from enum import Enum
from typing import TypeVar

from livekit.agents import APIConnectOptions
from livekit.agents.llm import LLM, ChatContext, function_tool
from livekit.agents.voice.amd import AMDCategory

# Provider request timeout. Google rejects a deadline under 10s.
CLASSIFIER_REQUEST_TIMEOUT_SECONDS = 10.0
# Total for one check: the first classifier gets its 3s try
# (``amd.CLASSIFIER_ATTEMPT_TIMEOUT_SECONDS``), the next one gets the rest.
# ``amd.ClassifierFailover`` applies it to the house checkers, AMD included;
# ``classify_speech`` applies it to a customer's own LLM too.
CLASSIFY_TIMEOUT_SECONDS = 5.0

# A str-valued enum: AMDCategory is ``(str, Enum)``, not a StrEnum, so the
# schema lists ``.value``, never ``str()`` (which gives "AMDCategory.HUMAN").
Label = TypeVar("Label", bound=Enum)


async def classify_speech(
    llm: LLM, prompt: str, *messages: str, labels: type[Label] = AMDCategory
) -> Label | None:
    """The label the model saved, one of ``labels``, or None when it saved
    none.

    Provider errors, bad labels and timeouts raise. Callers log errors by
    type only, since provider error bodies can hold the transcript. The
    whole check is capped at ``CLASSIFY_TIMEOUT_SECONDS``.
    """

    @function_tool(
        raw_schema={
            "name": "save_prediction",
            "description": "Save the speech category.",
            "parameters": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "enum": [x.value for x in labels]}
                },
                "required": ["label"],
            },
        }
    )
    async def save_prediction(raw_arguments: dict[str, object]) -> None:
        """Never run: the label is read from the tool call."""

    ctx = ChatContext()
    ctx.add_message(role="system", content=prompt)
    for message in messages:
        ctx.add_message(role="user", content=message)
    async with (
        asyncio.timeout(CLASSIFY_TIMEOUT_SECONDS),
        llm.chat(
            chat_ctx=ctx,
            tools=[save_prediction],
            tool_choice="required",
            conn_options=APIConnectOptions(
                max_retry=0, timeout=CLASSIFIER_REQUEST_TIMEOUT_SECONDS
            ),
        ) as stream,
    ):
        response = await stream.collect()
    for call in response.tool_calls:
        if call.name == "save_prediction":
            return labels(json.loads(call.arguments)["label"])
    return None
