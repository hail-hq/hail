"""The integrations Hail offers. A new integration is one entry in
``INTEGRATIONS`` plus its agent tools, and its id in the
``integration_connections_provider_check`` constraint (a migration).

The console does not list them: a customer types a tool's name and sees
the integrations that match (``search``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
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

Provider = Literal["zendesk", "google_calendar", "outlook_calendar", "highlevel"]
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
    # (docs/operations/integrations/).
    nango_integrations: dict[str, AuthMethod]
    # One sign-in can cover several of the tool's accounts: the connection
    # names the one the agents work in (``IntegrationConnection.account_id``).
    many_accounts: bool = False
    # Its agent tools find free times and book them (``<id>_find_times``,
    # ``<id>_book``).
    books: bool = False
    # Query parameters added to the tool's sign-in page address.
    sign_in_params: dict[str, str] = field(default_factory=dict)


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
    "google_calendar": Integration(
        id="google_calendar",
        name="Google Calendar",
        category="Calendar",
        description=(
            "Your agent sees when you are busy and books appointments in your "
            "calendar, on calls, texts and email."
        ),
        keywords=("google", "gcal", "calendar", "google workspace calendar"),
        nango_integrations={"google-calendar": "oauth"},
        books=True,
    ),
    "outlook_calendar": Integration(
        id="outlook_calendar",
        name="Outlook Calendar",
        category="Calendar",
        description=(
            "Your agent sees when you are busy and books appointments in your "
            "Outlook or Microsoft 365 calendar, on calls, texts and email."
        ),
        keywords=(
            "outlook",
            "microsoft",
            "microsoft outlook",
            "microsoft calendar",
            "microsoft 365 calendar",
            "microsoft365",
            "office 365 calendar",
            "office365",
            "calendar",
        ),
        nango_integrations={"outlook": "oauth"},
        books=True,
    ),
    "highlevel": Integration(
        id="highlevel",
        name="GoHighLevel",
        category="CRM",
        description=(
            "Your agent knows returning customers, saves new leads with what "
            "they need, and books appointments in your GoHighLevel calendars, "
            "on calls, texts and email."
        ),
        keywords=("highlevel", "high level", "go high level", "ghl", "crm"),
        nango_integrations={"highlevel": "oauth"},
        many_accounts=True,
        books=True,
        # The login opens in the sign-in window itself, not in a second one
        # that a browser may block.
        sign_in_params={"loginWindowOpenMode": "self"},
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
