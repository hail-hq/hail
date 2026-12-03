"""Which base URLs are OpenAI's own API. The voicebot sends those to the
Responses API, which takes function tools on every OpenAI model; some
reasoning models refuse tools in Chat Completions. Every other
OpenAI-compatible endpoint (gateways, proxies, other providers) stays on
Chat Completions."""

from __future__ import annotations

from hailhq.core.url_guard import UnsafeUrlError, connect_target, dns_name

__all__ = ["is_openai_api"]

_OPENAI_HOST = "api.openai.com"


def is_openai_api(base_url: str) -> bool:
    """True for ``https`` on ``api.openai.com`` or a regional host such as
    ``eu.api.openai.com``, with or without a trailing dot."""
    try:
        parsed, host, _port = connect_target(base_url)
    except UnsafeUrlError:
        return False
    host = dns_name(host)
    return parsed.scheme == "https" and (
        host == _OPENAI_HOST or host.endswith(f".{_OPENAI_HOST}")
    )
