"""Types every tool's request module shares."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["Account", "ToolError"]


class ToolError(RuntimeError):
    """The tool answered, but not with what Hail asked for."""


@dataclass(frozen=True)
class Account:
    """One of the accounts a sign-in covers. ``detail`` tells two with the
    same name apart (an address, say)."""

    id: str
    name: str
    detail: str
