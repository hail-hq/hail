"""The ``reasoning_effort`` each OpenAI model needs so Chat Completions
accepts function tools. Used by the voicebot for every OpenAI chat client
(house, workspace and per-call), so calls and texts with tools do not fail.

Some reasoning models refuse tools in ``/v1/chat/completions`` unless the
request turns reasoning off: "Function tools with reasoning_effort are not
supported for <model> in /v1/chat/completions. To use function tools, use
/v1/responses or set reasoning_effort to 'none'." Older models refuse the
field itself, so it is sent only to the models listed with a value."""

from __future__ import annotations

import logging
import re

from hailhq.core.url_guard import UnsafeUrlError, connect_target, dns_name

__all__ = ["TOOLS_REASONING_EFFORT", "base_model_id", "tools_reasoning_effort"]

logger = logging.getLogger(__name__)

# Base model id -> the ``reasoning_effort`` to send with tools, or None to
# send none (the LiveKit plugin's own default then applies). Each row was
# checked with one tool-enabled request to OpenAI's Chat Completions, with
# and without the value. See docs/operations/voice-llm.md.
TOOLS_REASONING_EFFORT: dict[str, str | None] = {
    # Refuse tools unless reasoning is off.
    "gpt-5.6": "none",
    "gpt-5.6-luna": "none",
    "gpt-5.6-sol": "none",
    "gpt-5.6-terra": "none",
    "gpt-6-luna": "none",
    "gpt-6-sol": "none",
    "gpt-6.1-terra": "none",
    # Take tools as sent. The plugin adds ``none`` or ``minimal`` to some.
    "gpt-4.1": None,
    "gpt-4o": None,
    "gpt-4o-mini": None,
    "gpt-5": None,
    "gpt-5-mini": None,
    "gpt-5-nano": None,
    "gpt-5.1": None,
    "gpt-5.2": None,
    "gpt-5.4": None,
    "gpt-5.4-mini": None,
    "gpt-5.4-nano": None,
    "gpt-5.5": None,
    "o3": None,
    # Refuse tools in Chat Completions at any value (they refuse ``none``);
    # only the Responses API takes tools for them.
    "gpt-6-astra": None,
    "gpt-6.1-sol": None,
    "gpt-6.2-astra": None,
    "gpt-6.2-sol": None,
    "gpt-6-astra-healthcare": None,
    "gpt-6.1-sol-healthcare": None,
    "gpt-6.2-astra-healthcare": None,
    "gpt-6.2-sol-healthcare": None,
}

_OPENAI_HOST = "api.openai.com"

_warned_models: set[str] = set()


def base_model_id(model: str) -> str:
    """``gpt-5.4-mini-2026-03-17`` -> ``gpt-5.4-mini``: drop OpenAI's dated
    snapshot suffix."""
    return re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)


def _is_openai(base_url: str) -> bool:
    """True for OpenAI's own endpoint, including regional ones
    (``eu.api.openai.com``) and a trailing-dot host."""
    try:
        parsed, host, _port = connect_target(base_url)
    except UnsafeUrlError:
        return False
    host = dns_name(host)
    return parsed.scheme == "https" and (
        host == _OPENAI_HOST or host.endswith(f".{_OPENAI_HOST}")
    )


def tools_reasoning_effort(model: str, base_url: str) -> str | None:
    """The ``reasoning_effort`` to send to ``model`` at ``base_url``, or None
    to send none. Other endpoints (OpenAI-compatible providers) get None:
    the table is about OpenAI's API. An OpenAI id missing from the table
    gets None and one warning: a lookup must never stop a call."""
    if not _is_openai(base_url):
        return None
    base = base_model_id(model)
    if base in TOOLS_REASONING_EFFORT:
        return TOOLS_REASONING_EFFORT[base]
    if base not in _warned_models:
        _warned_models.add(base)
        logger.warning(
            "model %r has no entry in TOOLS_REASONING_EFFORT "
            "(core/hailhq/core/providers/llm/reasoning.py); sending no "
            "reasoning_effort",
            model,
        )
    return None
