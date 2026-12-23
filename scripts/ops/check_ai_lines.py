"""Check every custom AI line saved before Hail checked lines on save.

Run once after the update, from the repo root of a checkout whose ``.env``
holds the production values (``Settings`` reads ``.env`` from the working
directory):

    uv run python scripts/ops/check_ai_lines.py
    uv run python scripts/ops/check_ai_lines.py --yes

Each agent line and workspace line with no check answer
(``ai_disclosure_line_tells_recording`` is NULL) is checked like a new line
(hailhq.core.ai_line_check.check_custom_line):

* passed: the line is stored as checked, with whether it says the call is
  recorded. Its next save is not refused.
* cleared: the line does not tell the person they are talking to an AI (or
  holds markup the voice cuts, or mixes alphabets in a word). The line is
  set to empty, so the agent says Hail's built-in AI line. The cleared
  lines are printed in full: keep them to answer the workspace owner.
* retry: the check could not run. The line is left as it is; run again.

Without ``--yes`` the script prints its plan and changes nothing. A row
saved again while the script runs keeps that save. Needs the text model
the API uses for the check (``ANTHROPIC_BACKUP_MODEL``, reached through
``ANTHROPIC_API_KEY`` or Bedrock).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from hailhq.core.ai_line_check import (
    LineResult,
    check_stored,
    store_result,
    unchecked_lines,
)
from hailhq.core.db import dispose_engine, session_scope
from hailhq.core.providers.llm.document_reader import text_reader_configured


def report(results: list[LineResult]) -> list[str]:
    """One line per result, then each cleared line in full as JSON."""
    lines = [
        f"{r.outcome:7} {r.stored.owner:9} {r.stored.key}"
        + (f" ({r.reason})" if r.reason else "")
        for r in results
    ]
    counts = {
        o: sum(r.outcome == o for r in results) for o in ("passed", "cleared", "retry")
    }
    lines.append(
        f"{len(results)} unchecked lines: "
        + ", ".join(f"{n} {o}" for o, n in counts.items())
    )
    for r in results:
        if r.outcome == "cleared":
            lines.append(
                json.dumps(
                    {
                        "owner": r.stored.owner,
                        "key": str(r.stored.key),
                        "organization_id": str(r.stored.organization_id),
                        "line": r.stored.line,
                    },
                    ensure_ascii=False,
                )
            )
    return lines


async def run(apply: bool) -> list[str]:
    try:
        async with session_scope() as db:
            stored = await unchecked_lines(db)
        # No connection is held while the model reads the lines.
        results = await check_stored(stored)
        lines = report(results)
        if apply:
            async with session_scope() as db:
                changed = [await store_result(db, r) for r in results]
                await db.commit()
            skipped = sum(
                1 for r, c in zip(results, changed) if r.outcome != "retry" and not c
            )
            lines.append(
                f"Wrote {sum(changed)} rows; {skipped} saved again meanwhile, kept."
            )
        return lines
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="write the results")
    args = parser.parse_args(argv)
    if not text_reader_configured():
        print(
            "ERROR: no text model configured: set ANTHROPIC_BACKUP_MODEL "
            "and ANTHROPIC_API_KEY (or the Bedrock region).",
            file=sys.stderr,
        )
        return 2
    print("\n".join(asyncio.run(run(args.yes))))
    if not args.yes:
        print("Dry run: nothing changed. Add --yes to write these results.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
