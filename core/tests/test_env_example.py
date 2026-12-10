"""`.env.example` stays clear: each API key names the API it calls, says
what Hail uses it for, and maps to a setting the code reads.

The rule lives in AGENTS.md ("One key per API, named after that API").
"""

import re
from collections import Counter
from pathlib import Path

from hailhq.core.config import Settings

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"

# Keys read outside the Python services (Caddy, Terragrunt, the deploy
# scripts, the MCP container). Each one needs no Settings field.
READ_OUTSIDE_PYTHON = {
    "CADDY_ACME_EMAIL",
    "HAIL_ASSET_ALLOWED_ORIGINS",
    "HAIL_DOMAIN",
    "HAIL_IAM_USER_NAME",
    "HAIL_MCP_URL",
    "HAIL_SES_TRACKING_DOMAIN",
    "HAIL_SES_TRACKING_ENABLED",
    "HAIL_TERRAFORM_LOCK_TABLE",
    "HAIL_TERRAFORM_STATE_BUCKET",
    "HAIL_TERRAFORM_STATE_REGION",
    "HAIL_TRACKING_DOMAIN",
    "OPENROUTER_API_KEY",  # scripts/ops/reply_model_eval.py and hail-website marketing scripts
}

# Vendor-only names that do not say which API the key calls. Google's SDKs
# also read GOOGLE_API_KEY by themselves, so a key under that name could be
# sent to an API it was not made for.
VENDOR_ONLY_NAMES = {"GOOGLE_API_KEY"}

_KEY_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=")


def _lines() -> list[str]:
    return ENV_EXAMPLE.read_text().splitlines()


def _keys() -> list[str]:
    return [m.group(1) for line in _lines() if (m := _KEY_LINE.match(line))]


def test_each_key_is_listed_once() -> None:
    dupes = [k for k, n in Counter(_keys()).items() if n > 1]
    assert not dupes, f"listed more than once in .env.example: {dupes}"


def test_each_key_is_read_by_the_code() -> None:
    fields = {name.upper() for name in Settings.model_fields}
    unread = [k for k in _keys() if k not in fields and k not in READ_OUTSIDE_PYTHON]
    assert not unread, (
        f"no Settings field reads {unread}: add one in core/hailhq/core/config.py, "
        "or list the key in READ_OUTSIDE_PYTHON with the tool that reads it"
    )


def test_api_keys_name_their_api() -> None:
    vague = [k for k in _keys() if k in VENDOR_ONLY_NAMES]
    assert not vague, (
        f"{vague} names a vendor, not an API: name the key after the API it "
        "calls (GEMINI_API_KEY, GOOGLE_CLOUD_API_KEY)"
    )


def test_each_api_key_says_what_it_is_for() -> None:
    lines = _lines()
    bare = [
        m.group(1)
        for i, line in enumerate(lines)
        if (m := _KEY_LINE.match(line))
        and m.group(1).endswith("_API_KEY")
        and not (i and lines[i - 1].startswith("#"))
    ]
    assert not bare, (
        f"{bare} need a comment right above them: the API each one calls "
        "and what Hail uses it for"
    )
