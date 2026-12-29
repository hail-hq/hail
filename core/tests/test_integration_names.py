"""Hail adds integrations at any time, so general code and API text never
names one of them as if it were the list (AGENTS.md, Invariants)."""

from pathlib import Path

import pytest
from hailhq.core.integrations.accounts import HOOKS
from hailhq.core.integrations.catalog import INTEGRATIONS

ROOT = Path(__file__).resolve().parents[2]

# About one integration, or the catalog itself.
ABOUT_ONE = {
    "core/hailhq/core/agent_tools/calendar.py",
    "core/hailhq/core/agent_tools/highlevel.py",
    "core/hailhq/core/agent_tools/zendesk.py",
    "core/hailhq/core/integrations/calendar.py",
    "core/hailhq/core/integrations/catalog.py",
    "core/hailhq/core/integrations/highlevel.py",
    "core/hailhq/core/integrations/zendesk.py",
}
PACKAGES = ("api", "core", "voicebot", "mcp", "sdk")
NAMES = sorted(i.name for i in INTEGRATIONS.values())
# About integrations in general: not even an id. A tool's setup, app id and
# behavior live in its own module and on its own docs page.
NO_IDS = (
    ".env.example",
    "api/hailhq/api/routes/integrations.py",
    "core/hailhq/core/config.py",
    "core/hailhq/core/integrations/store.py",
    "docs/operations/integrations.md",
    "docs/public/agents.md",
)


def _general_files() -> list[Path]:
    found = [
        p
        for package in PACKAGES
        for p in (ROOT / package).glob("hail*/**/*.py")
        if p.relative_to(ROOT).as_posix() not in ABOUT_ONE
    ]
    return [*found, ROOT / "openapi/openapi.yaml"]


@pytest.mark.parametrize("name", NAMES)
def test_general_text_names_no_single_integration(name: str) -> None:
    files = _general_files()
    assert len(files) > 100
    named = [
        p.relative_to(ROOT).as_posix()
        for p in files
        if name in p.read_text(encoding="utf-8")
    ]
    assert named == [], f"{name}: say the kind of tool instead (help desk, calendar)"


@pytest.mark.parametrize("path", NO_IDS)
def test_general_files_hold_no_integration_id(path: str) -> None:
    text = (ROOT / path).read_text(encoding="utf-8").lower()
    words = {i.id for i in INTEGRATIONS.values()} | {n.lower() for n in NAMES}
    assert [w for w in sorted(words) if w in text] == []


def test_a_tool_with_many_accounts_can_list_them() -> None:
    """The catalog's flag and the tool's hooks say the same."""
    flagged = {i.id for i in INTEGRATIONS.values() if i.many_accounts}
    assert flagged == {p for p, h in HOOKS.items() if h.many is not None}
