"""The first thinking-off value to send each Anthropic model. Used by the
voicebot's house LLM and by the document reader. It is only a first guess:
a model that refuses the value gets the request again with the next one
(``refused_options.py``), so a model missing here still works."""

from __future__ import annotations

import re

__all__ = ["THINKING_OFF", "base_model_id", "thinking_off"]

# Sonnet 5.5 rejects ``disabled`` and takes ``between_tools``; Opus 5.5
# cannot turn it off (None: send no thinking value). Keys are first-party
# ids; ``base_model_id`` maps a Bedrock id onto them.
THINKING_OFF: dict[str, dict[str, str] | None] = {
    "claude-sonnet-5-5": {"type": "between_tools"},
    "claude-haiku-5-5": {"type": "disabled"},
    "claude-opus-5-5": None,
}


def base_model_id(model: str) -> str:
    """``eu.anthropic.claude-sonnet-5-5-v1:0`` -> ``claude-sonnet-5-5``: drop
    the region prefix, ``anthropic.``, a date (``-20260101``) and the
    version suffix."""
    base = model.rsplit("anthropic.", 1)[-1]
    return re.sub(r"(-\d{8})?(-v\d+)?(:\d+)?$", "", base)


def thinking_off(model: str) -> dict[str, str] | None:
    """The model's thinking-off value, or None when the model cannot turn
    thinking off (send no thinking value then). An id missing from the
    table gets ``disabled``; ``refused_options.py`` moves it on if the model
    refuses that."""
    return THINKING_OFF.get(base_model_id(model), {"type": "disabled"})
