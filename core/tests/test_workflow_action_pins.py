"""Every outside GitHub Action is pinned to a full commit SHA.

A tag such as ``v4`` can be moved to other code by whoever controls the
action's repository, and that code would run with this repository's
secrets. A commit SHA cannot change. Dependabot keeps the pins current
(``.github/dependabot.yml``).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / ".github"
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.MULTILINE)
# An action at a commit, or a container image at its digest.
PINNED = re.compile(
    r"^(?:[\w.-]+/[\w./-]+@[0-9a-f]{40}|docker://[^@\s]+@sha256:[0-9a-f]{64})$"
)


def _files() -> list[Path]:
    """Workflows and composite actions: both run with the repository's
    secrets."""
    return sorted(
        [*GITHUB.glob("workflows/*.y*ml"), *GITHUB.glob("actions/**/action.y*ml")]
    )


def _outside_actions() -> list[tuple[str, str]]:
    found = []
    for path in _files():
        for raw in USES.findall(path.read_text()):
            ref = raw.strip("'\"")
            # A local action or reusable workflow is this repository's code.
            if not ref.startswith("./"):
                found.append((str(path.relative_to(ROOT)), ref))
    return found


def test_workflows_use_outside_actions():
    assert _outside_actions()


def test_every_outside_action_is_pinned_to_a_commit():
    loose = [
        f"{name}: {ref}" for name, ref in _outside_actions() if not PINNED.match(ref)
    ]
    assert not loose, "pin these to a full commit SHA:\n" + "\n".join(loose)


@pytest.mark.parametrize(
    "ref",
    [
        "actions/checkout@" + "a" * 40,
        "docker://ghcr.io/example/tool@sha256:" + "b" * 64,
    ],
)
def test_a_commit_or_an_image_digest_counts_as_pinned(ref):
    assert PINNED.match(ref)


@pytest.mark.parametrize(
    "ref", ["actions/checkout@v4", "actions/checkout@main", "docker://alpine:3"]
)
def test_a_tag_or_a_branch_does_not(ref):
    assert not PINNED.match(ref)


def test_dependabot_updates_the_pins():
    config = (ROOT / ".github" / "dependabot.yml").read_text()
    assert "package-ecosystem: github-actions" in config
