"""Sync the gender of each preset speech voice into core/hailhq/core/preset_voice_genders.json.

    uv run python scripts/ops/sync_voice_genders.py --env-file .env

The voicebot reads the file to pick a backup voice of the same gender as the
call's voice (core/hailhq/core/voice_genders.py). A call never loads a
provider's voice list, so the list is saved here once a week instead.

Providers:
- Gemini: GET /v1beta/voices on the Gemini API, the same list the voice
  picker reads (hailhq.core.voice_catalog). Needs GOOGLE_API_KEY.

Read-only: only GET requests. Merge rules:
- A synced provider's voices are replaced by what the provider returns.
  Rows with no gender are skipped. Other providers' voices are kept.
- A list far shorter than the one in the file is refused, and the file is
  left unchanged.
- The file has no timestamp, so a week with no change opens no pull request.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from hailhq.core.voice_catalog import _fetch_preset_voices

ROOT = Path(__file__).resolve().parents[2]
GENDERS_FILE = ROOT / "core" / "hailhq" / "core" / "preset_voice_genders.json"
GENDERS = frozenset({"female", "male", "neutral"})
# Refuse a list shorter than this share of the voices already in the file.
SHRINK_FLOOR = 0.8
# Provider -> the env var that holds the key its voice list needs.
PROVIDER_KEYS = {"gemini": "GOOGLE_API_KEY"}


class VoicesShrunk(Exception):
    """A list came back far shorter than the file; the file is left unchanged."""


def load_env_file(path: Path) -> None:
    """Set each KEY=value of an env file that the environment does not set."""
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not line.lstrip().startswith("#"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)


def genders_from_rows(rows: list[dict]) -> dict[str, str]:
    """{voice id in lower case: gender}, sorted; rows with no gender skipped."""
    found: dict[str, str] = {}
    for row in rows:
        voice_id = str(row.get("id") or "").strip().casefold()
        gender = str(row.get("gender") or "").strip().casefold()
        if voice_id and gender in GENDERS:
            found[voice_id] = gender
    return dict(sorted(found.items()))


def merge(current: dict, provider: str, genders: dict[str, str]) -> dict:
    """The file with ``provider``'s voices replaced, or VoicesShrunk."""
    old = current.get(provider) or {}
    if len(genders) < len(old) * SHRINK_FLOOR:
        raise VoicesShrunk(
            f"{provider}: {len(genders)} voices returned, {len(old)} in the file"
        )
    merged = dict(current)
    merged[provider] = genders
    return dict(sorted(merged.items()))


def render(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def summary(current: dict, merged: dict) -> str:
    lines = [
        "Weekly sync of preset voice genders (scripts/ops/sync_voice_genders.py).",
        "",
    ]
    for provider, genders in merged.items():
        old = current.get(provider) or {}
        added = sorted(set(genders) - set(old))
        removed = sorted(set(old) - set(genders))
        changed = sorted(v for v in set(genders) & set(old) if genders[v] != old[v])
        lines.append(
            f"- {provider}: {len(genders)} voices, {len(added)} added, "
            f"{len(removed)} removed, {len(changed)} changed gender"
        )
        for voice in changed:
            lines.append(f"  - {voice}: {old[voice]} -> {genders[voice]}")
    return "\n".join(lines) + "\n"


async def fetch(provider: str, key: str) -> dict[str, str]:
    return genders_from_rows(await _fetch_preset_voices(provider, key))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--summary-file", type=Path)
    args = parser.parse_args(argv)
    if args.env_file:
        load_env_file(args.env_file)
    current = json.loads(GENDERS_FILE.read_text()) if GENDERS_FILE.exists() else {}
    merged = current
    for provider, env_key in PROVIDER_KEYS.items():
        key = os.environ.get(env_key, "").strip()
        if not key:
            print(f"{provider}: {env_key} is not set", file=sys.stderr)
            return 1
        try:
            merged = merge(merged, provider, asyncio.run(fetch(provider, key)))
        except VoicesShrunk as exc:
            print(f"Refused: {exc}", file=sys.stderr)
            return 1
    GENDERS_FILE.write_text(render(merged))
    report = summary(current, merged)
    print(report, file=sys.stderr)
    if args.summary_file:
        args.summary_file.write_text(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
