"""The integrations Hail offers. A new integration is one entry in
``INTEGRATIONS`` plus its agent tools.

The console does not list them: a customer types a tool's name and sees
the integrations that match (``search``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

__all__ = [
    "INTEGRATIONS",
    "MIN_QUERY_CHARS",
    "AuthMethod",
    "Integration",
    "Provider",
    "auth_method_of",
    "get_integration",
    "search",
]

Provider = Literal["zendesk"]
AuthMethod = Literal["oauth", "api_token"]

# Fewer characters than this match nothing, so one letter never lists
# everything.
MIN_QUERY_CHARS: Final = 2


@dataclass(frozen=True)
class Integration:
    id: Provider
    name: str
    category: str
    description: str
    # Other words a customer may type to find it (lowercase).
    keywords: tuple[str, ...]
    # The Nango integration ids (unique keys) a customer may connect with,
    # each with how it signs in. Set up once in Nango with exactly these ids
    # (docs/operations/integrations.md).
    nango_integrations: dict[str, AuthMethod]


INTEGRATIONS: Final[dict[str, Integration]] = {
    "zendesk": Integration(
        id="zendesk",
        name="Zendesk",
        category="Help desk",
        description=(
            "Your agent finds the caller's tickets, opens new tickets and adds "
            "notes to existing ones, on calls, texts and email."
        ),
        keywords=("zendesk", "zen desk"),
        nango_integrations={"zendesk": "oauth", "zendesk-api-key": "api_token"},
    ),
}


def get_integration(provider: str) -> Integration | None:
    return INTEGRATIONS.get(provider)


def auth_method_of(integration: Integration, nango_key: str) -> AuthMethod | None:
    """How a connection made with ``nango_key`` signs in; None when the key
    is not one of the integration's."""
    return integration.nango_integrations.get(nango_key)


def _words(integration: Integration) -> tuple[str, ...]:
    return (integration.name.lower(), *integration.keywords)


def search(query: str) -> list[Integration]:
    """The integrations whose name or a keyword starts with ``query``
    (case and surrounding spaces ignored). Empty for a query shorter than
    ``MIN_QUERY_CHARS``."""
    q = " ".join(query.lower().split())
    if len(q) < MIN_QUERY_CHARS:
        return []
    return [i for i in INTEGRATIONS.values() if any(w.startswith(q) for w in _words(i))]
