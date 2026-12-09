"""Every third-party GitHub Action is pinned to a full commit SHA.

A tag such as ``v4`` can be moved to other code by whoever controls the
action's repository, and that code would run with this repository's
secrets (deploy key, cloud access, package publishing). A commit SHA cannot
change. GitHub's own actions (``actions/``) and Docker's (``docker/``) keep
their major version tag, for readable workflows. Dependabot keeps the pins
current (``.github/dependabot.yml``).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / ".github"
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.MULTILINE)
# Owners whose actions may use a version tag.
TAGGED_OWNERS = {"actions", "docker"}
# A version tag such as v4 or v4.4.0: never a branch such as main.
VERSION_TAG = re.compile(r"^[\w.-]+/[\w./-]+@v\d+(?:\.\d+){0,2}$")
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


def _third_party_actions() -> list[tuple[str, str]]:
    found = []
    for path in _files():
        for raw in USES.findall(path.read_text()):
            ref = raw.strip("'\"")
            # A local action or reusable workflow is this repository's code,
            # and GitHub's and Docker's own actions may keep their tag.
            if ref.startswith("./") or ref.split("/", 1)[0] in TAGGED_OWNERS:
                continue
            found.append((str(path.relative_to(ROOT)), ref))
    return found


def test_github_and_docker_actions_use_a_version_tag_or_a_commit():
    loose = []
    for path in _files():
        for raw in USES.findall(path.read_text()):
            ref = raw.strip("'\"")
            if ref.split("/", 1)[0] not in TAGGED_OWNERS:
                continue
            if not (VERSION_TAG.match(ref) or PINNED.match(ref)):
                loose.append(f"{path.relative_to(ROOT)}: {ref}")
    assert not loose, "use a version tag (v4) or a commit SHA:\n" + "\n".join(loose)


@pytest.mark.parametrize("ref", ["actions/checkout@v4", "docker/login-action@v3.7.0"])
def test_a_version_tag_counts(ref):
    assert VERSION_TAG.match(ref)


@pytest.mark.parametrize("ref", ["actions/checkout@main", "actions/checkout@v4-beta"])
def test_a_branch_is_not_a_version_tag(ref):
    assert not VERSION_TAG.match(ref)


def test_workflows_use_third_party_actions():
    assert _third_party_actions()


def test_every_third_party_action_is_pinned_to_a_commit():
    loose = [
        f"{name}: {ref}"
        for name, ref in _third_party_actions()
        if not PINNED.match(ref)
    ]
    assert not loose, "pin these to a full commit SHA:\n" + "\n".join(loose)


@pytest.mark.parametrize(
    "ref",
    [
        "appleboy/ssh-action@" + "a" * 40,
        "docker://ghcr.io/example/tool@sha256:" + "b" * 64,
    ],
)
def test_a_commit_or_an_image_digest_counts_as_pinned(ref):
    assert PINNED.match(ref)


@pytest.mark.parametrize(
    "ref", ["appleboy/ssh-action@v1", "appleboy/ssh-action@main", "docker://alpine:3"]
)
def test_a_tag_or_a_branch_does_not(ref):
    assert not PINNED.match(ref)


def test_dependabot_updates_the_pins():
    config = (ROOT / ".github" / "dependabot.yml").read_text()
    assert "package-ecosystem: github-actions" in config
