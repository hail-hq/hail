"""Per-model request settings for Anthropic models: how each one turns
thinking off, and which ones accept a prefilled assistant turn. Used by the
voicebot's LLMs and by the document reader, so each model gets the request
shape it takes. A new model needs one entry here, nowhere else."""

from __future__ import annotations

import logging
import re

__all__ = [
    "PREFILL_OK",
    "THINKING_OFF",
    "accepts_prefill",
    "base_model_id",
    "thinking_off",
]

logger = logging.getLogger(__name__)

# Sonnet 5.5 rejects ``disabled`` and takes ``between_tools``; Opus 5.5
# cannot turn it off (None: send no thinking value). Keys are first-party
# ids; ``base_model_id`` maps a Bedrock id onto them.
THINKING_OFF: dict[str, dict[str, str] | None] = {
    "claude-sonnet-5-5": {"type": "between_tools"},
    "claude-haiku-5-5": {"type": "disabled"},
    "claude-opus-5-5": None,
}

# Models that accept a request ending with an assistant message (prefill).
# Claude 4.6 and later reject it with a 400, so every model not listed here
# gets a trailing user turn instead: a new model works with no entry. Add a
# model only after a live request ending in an assistant turn returns 200.
PREFILL_OK: frozenset[str] = frozenset(
    {
        "claude-haiku-4-5",
        "claude-opus-4-5",
    }
)

_warned_models: set[str] = set()


def base_model_id(model: str) -> str:
    """``eu.anthropic.claude-sonnet-5-5-v1:0`` -> ``claude-sonnet-5-5``: drop
    the region prefix, ``anthropic.``, a date (``-20260101``) and the
    version suffix."""
    base = model.rsplit("anthropic.", 1)[-1]
    return re.sub(r"(-\d{8})?(-v\d+)?(:\d+)?$", "", base)


def thinking_off(model: str) -> dict[str, str] | None:
    """The model's thinking-off value, or None when the model cannot turn
    thinking off (send no thinking value then). An id missing from the
    table gets ``disabled`` and one warning: a lookup must never stop a
    call."""
    base = base_model_id(model)
    if base in THINKING_OFF:
        return THINKING_OFF[base]
    if base not in _warned_models:
        _warned_models.add(base)
        logger.warning(
            "model %r has no entry in THINKING_OFF "
            "(core/hailhq/core/providers/llm/thinking.py); using thinking disabled",
            model,
        )
    return {"type": "disabled"}


def accepts_prefill(model: str) -> bool:
    """True when the model takes a request that ends with an assistant
    message. Unknown ids get False: an extra user turn is harmless, a
    rejected request ends the reply."""
    return base_model_id(model) in PREFILL_OK
