"""Every outside GitHub Action is pinned to a full commit SHA.

A tag such as ``v4`` can be moved to other code by whoever controls the
action's repository, and that code would run with this repository's
secrets. A commit SHA cannot change. Dependabot keeps the pins current
(``.github/dependabot.yml``).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.MULTILINE)
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def _outside_actions() -> list[tuple[str, str]]:
    found = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for ref in USES.findall(path.read_text()):
            # A local action or reusable workflow is this repository's code.
            if not ref.startswith("./"):
                found.append((path.name, ref))
    return found


def test_workflows_use_outside_actions():
    assert _outside_actions()


def test_every_outside_action_is_pinned_to_a_commit():
    loose = [
        f"{name}: {ref}" for name, ref in _outside_actions() if not PINNED.match(ref)
    ]
    assert not loose, "pin these to a full commit SHA:\n" + "\n".join(loose)


def test_dependabot_updates_the_pins():
    config = (ROOT / ".github" / "dependabot.yml").read_text()
    assert "package-ecosystem: github-actions" in config
