"""What general code asks about the account behind a sign-in, whatever the
tool. A tool's own module answers (``HOOKS``), so the API and the store never
name one. A new tool adds an entry only when it can answer something here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from hailhq.core.integrations import calendar, highlevel
from hailhq.core.integrations.tool_types import Account
from hailhq.core.models import IntegrationConnection

__all__ = ["HOOKS", "ManyAccounts", "ToolHooks"]


@dataclass(frozen=True)
class ManyAccounts:
    """For a tool whose one sign-in can cover several accounts
    (``catalog.Integration.many_accounts``)."""

    # Whether the sign-in service has written what the sign-in covers.
    known: Callable[[dict[str, Any]], bool]
    # The id of the one account it covers, or "" when it may cover several.
    own: Callable[[dict[str, Any]], str]
    # Every account it covers.
    read: Callable[[IntegrationConnection], Awaitable[list[Account]]]


@dataclass(frozen=True)
class ToolHooks:
    # The account's name or email address, to label the connection.
    account_name: Callable[[IntegrationConnection], Awaitable[str]] | None = None
    many: ManyAccounts | None = None
    # Removes Hail's app from the connection's account.
    uninstall: Callable[[IntegrationConnection], Awaitable[None]] | None = None


HOOKS: Final[dict[str, ToolHooks]] = {
    **{p: ToolHooks(account_name=calendar.account_name) for p in calendar.PROVIDERS},
    highlevel.PROVIDER: ToolHooks(
        account_name=highlevel.account_name,
        many=ManyAccounts(
            known=highlevel.sign_in_known,
            own=highlevel.location_id,
            read=highlevel.accounts,
        ),
        uninstall=highlevel.uninstall,
    ),
}
