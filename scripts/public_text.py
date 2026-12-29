"""Fail when committed text shows internal notes. The repo is public (AGENTS.md).
Also checks one copy rule on public text: "email inbox", never "inbox" alone.

Reads every tracked text file, plus the pull request title and body when
PR_TEXT is set. Run: python3 scripts/public_text.py
"""

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GAP = r"[\s#*/>]+"  # a phrase can wrap onto the next comment line
DATE = r"20\d\d-\d\d-\d\d"
RULES = {
    "says who decided it (state the rule and its reason)": re.compile(
        rf"\b(owner|founder)('s)?{GAP}(decisions?|rulings?|policy|task)\b"
        rf"|\b(owner|founder),?{GAP}{DATE}"
        rf"|\bdecided{GAP}on{GAP}{DATE}",
        re.IGNORECASE,
    ),
    "shows a margin or an internal cost": re.compile(
        rf"\d{GAP}?%{GAP}(gross{GAP})?margin\b|\bnegative{GAP}margin\b|\bCOGS\b",
        re.IGNORECASE,
    ),
    "shows a home folder": re.compile(r"/Users/(?!me/|you/|<)[a-z][\w.-]*/"),
}
# Public copy says "email inbox", never "inbox" alone.
INBOX = re.compile(r"(?<![/\w-])(?<!email )(?<!email\n)inbox(es)?\b", re.IGNORECASE)
COPY = re.compile(
    r"README\.md|mcp/server\.json|\.cursor-plugin/plugin\.json|docs/public/.*\.md"
)
# The rules themselves.
SKIP = {"scripts/public_text.py", "AGENTS.md"}


def findings(name: str, text: str) -> list[str]:
    rules = dict(RULES)
    if COPY.fullmatch(name):
        rules['must say "email inbox"'] = INBOX
    return [
        f"{name}:{text.count(chr(10), 0, m.start()) + 1}: {why}: "
        + " ".join(m.group(0).split())
        for why, rule in rules.items()
        for m in rule.finditer(text)
    ]


def main() -> int:
    names = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split("\0")
    found = findings("pull request text", os.environ.get("PR_TEXT", ""))
    for name in names:
        path = ROOT / name
        if not name or name in SKIP or path.is_symlink() or not path.is_file():
            continue
        try:
            found += findings(name, path.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            continue
    print("\n".join(found) or "No internal notes found.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
