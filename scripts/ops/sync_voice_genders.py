"""Sync the gender of each preset speech voice into core/hailhq/core/preset_voice_genders.json.

    uv run python scripts/ops/sync_voice_genders.py --env-file .env

The voicebot reads the file to pick a backup voice of the same gender as the
call's voice (core/hailhq/core/voice_genders.py). A call never loads a
provider's voice list, so the list is saved here once a week instead.

Providers:
- Gemini: GET /v1beta/voices on the Gemini API, the same list the voice
  picker reads (hailhq.core.voice_catalog), as Hail's Google Cloud service
  account. Needs GOOGLE_CLOUD_PROJECT and GOOGLE_APPLICATION_CREDENTIALS.

Read-only: only GET requests. Merge rules:
- A synced provider's voices are replaced by what the provider returns.
  Rows with no gender are skipped. Other providers' voices are kept.
- A list far shorter than the one in the file is refused, and the file is
  left unchanged.
- A list that drops a backup pick (PRESET_BACKUP_VOICES in
  core/hailhq/core/voice_genders.py) or an accent's voice (ACCENTS in
  core/hailhq/core/approved_voices.py), or gives it another gender, is
  refused too: the weekly pull request runs no tests, so the sync checks the
  picks.
- The file has no timestamp, so a week with no change opens no pull request.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path

from hailhq.core.approved_voices import ACCENTS
from hailhq.core.config import settings
from hailhq.core.voice_catalog import _fetch_preset_voices
from hailhq.core.voice_genders import PRESET_BACKUP_VOICES

ROOT = Path(__file__).resolve().parents[2]
GENDERS_FILE = ROOT / "core" / "hailhq" / "core" / "preset_voice_genders.json"
GENDERS = frozenset({"female", "male", "neutral"})
# Refuse a list shorter than this share of the voices already in the file.
SHRINK_FLOOR = 0.8
# Provider -> the env var its voice list needs (Gemini: the Google Cloud
# project, whose service account signs the request).
PROVIDER_KEYS = {"gemini": "GOOGLE_CLOUD_PROJECT"}


class Refused(Exception):
    """A list the sync does not write; the file is left unchanged."""


class VoicesShrunk(Refused):
    """A list came back far shorter than the file."""


class BackupPickChanged(Refused):
    """A backup pick is missing from the list, or has another gender."""


def load_env_file(path: Path) -> None:
    """Set each KEY=value of an env file that the environment does not set.

    Reads ``export KEY=value``, quoted values (a ``#`` inside quotes is kept),
    and drops a `` # comment`` after an unquoted value.
    """
    for line in path.read_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if not (sep and key):
            continue
        value = value.strip()
        if value and value[0] in "\"'":
            end = value.find(value[0], 1)
            value = value[1:end] if end != -1 else value[1:]
        else:
            value = re.split(r"\s#", value, maxsplit=1)[0].rstrip()
        os.environ.setdefault(key, value)


def genders_from_rows(rows: list[dict]) -> dict[str, str]:
    """{voice id in lower case: gender}, sorted; rows with no gender skipped."""
    found: dict[str, str] = {}
    for row in rows:
        voice_id = str(row.get("id") or "").strip().casefold()
        gender = str(row.get("gender") or "").strip().casefold()
        if voice_id and gender in GENDERS:
            found[voice_id] = gender
    return dict(sorted(found.items()))


def kept_voices() -> dict[str, dict[str, tuple[str, ...]]]:
    """The voices each list must keep, by provider and gender: the backup
    picks, then every accent's voices."""
    kept = {
        provider: {gender: tuple(voices) for gender, voices in picks.items()}
        for provider, picks in PRESET_BACKUP_VOICES.items()
    }
    for accent in ACCENTS:
        for voice in accent.voices:
            by_gender = kept.setdefault(voice.provider, {})
            by_gender[voice.gender] = (*by_gender.get(voice.gender, ()), voice.voice_id)
    return kept


def merge(
    current: dict,
    provider: str,
    genders: dict[str, str],
    picks: dict[str, dict[str, tuple[str, ...]]] | None = None,
) -> dict:
    """The file with ``provider``'s voices replaced, or Refused.

    ``picks`` defaults to PRESET_BACKUP_VOICES and the accents' voices: each
    pick must keep its gender.
    """
    old = current.get(provider) or {}
    if len(genders) < len(old) * SHRINK_FLOOR:
        raise VoicesShrunk(
            f"{provider}: {len(genders)} voices returned, {len(old)} in the file"
        )
    picks = kept_voices() if picks is None else picks
    for gender, voices in (picks.get(provider) or {}).items():
        for voice in voices:
            found = genders.get(voice.casefold())
            if found != gender:
                raise BackupPickChanged(
                    f"{provider}: backup voice {voice} is {found or 'missing'}, "
                    f"not {gender}. Change PRESET_BACKUP_VOICES or ACCENTS first."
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
        # Settings were read at import, before this file: the Gemini list
        # signs in through settings.google_cloud_project.
        settings.google_cloud_project = os.environ.get(
            "GOOGLE_CLOUD_PROJECT", settings.google_cloud_project
        )
    current = json.loads(GENDERS_FILE.read_text()) if GENDERS_FILE.exists() else {}
    merged = current
    for provider, env_key in PROVIDER_KEYS.items():
        key = os.environ.get(env_key, "").strip()
        if not key:
            print(f"{provider}: {env_key} is not set", file=sys.stderr)
            return 1
        try:
            merged = merge(merged, provider, asyncio.run(fetch(provider, key)))
        except Refused as exc:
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
