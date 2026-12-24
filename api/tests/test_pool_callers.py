"""Every caller of ``claim_pool_number``, and what keeps it to the phones
a pool number may reach.

A Hail pool number is the operator's, not a workspace's. A workspace's own
calls and texts go out from its own number, free trial calls aside. A pool
number reaches only a
phone the workspace proved with a code (``phone_proved_by_code``), or the
phone a code check is proving right now. A new caller fails this test until
it is added here with its guard and a test of that guard.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("api/hailhq", "core/hailhq", "voicebot/hailhq", "mcp/hailhq", "scripts")

# Module → what guards its pool claim, and the test that checks the guard.
ALLOWED = {
    # A free trial call, only to a phone proved with a code
    # (hailhq.core.call_trial), and the self-hosted operator key
    # (``auth_kind == "shared"``), whose pool is the operator's own numbers.
    # Any other call of a workspace with no number of its own gets a 422.
    # test_calls_api.py: test_post_calls_without_a_number_of_its_own_is_refused,
    # test_trial_call_goes_only_to_a_phone_proved_by_code,
    # test_post_calls_falls_back_to_pool_for_the_operator_key.
    "api/hailhq/api/routes/calls.py",
    # Hail's welcome call: only to a phone proved with a code.
    # test_welcome_calls.py: test_a_phone_not_proved_by_code_waits_for_its_proof.
    "api/hailhq/api/welcome_calls.py",
    # Browser session test texts: only to a phone proved with a code, in a
    # country Hail sells numbers in.
    # test_browser_messaging.py: test_pool_texts_only_a_phone_proved_by_code.
    "api/hailhq/api/browser_messaging.py",
    # The phone system ownership check call: reads a code to the connected
    # number it is proving.
    "api/hailhq/api/connected_numbers.py",
    # The phone check code call: reads a code to the phone it is proving.
    "api/hailhq/api/routes/phone_checks.py",
}


def _callers() -> set[str]:
    found: set[str] = set()
    for package in PACKAGES:
        for path in (ROOT / package).rglob("*.py"):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else func.attr if isinstance(func, ast.Attribute) else None
                )
                if name == "claim_pool_number":
                    found.add(path.relative_to(ROOT).as_posix())
    return found


def test_every_pool_caller_is_listed_with_its_guard() -> None:
    callers = _callers()
    assert callers - ALLOWED == set(), (
        "New caller of claim_pool_number: a pool number reaches only a phone "
        "the workspace proved with a code. Guard it with phone_proved_by_code, "
        "test the guard, then list it in ALLOWED."
    )
    # A caller that went away leaves the list too.
    assert ALLOWED - callers == set()
