"""Hail's signup welcome call: the rules shared by the API and the voicebot."""

from __future__ import annotations

import uuid

from hailhq.core import welcome_calls
from hailhq.core.models import WelcomeCall
from hailhq.core.schemas import WELCOME_CALL_METADATA_PREFIX


def _check(name: str) -> str:
    return next(
        str(c.sqltext) for c in WelcomeCall.__table__.constraints if c.name == name
    )


def test_table_checks_match_the_rules() -> None:
    statuses = ",".join(f"'{s}'" for s in welcome_calls.STATUSES)
    assert _check("welcome_calls_status_check") == f"status IN ({statuses})"
    assert _check("welcome_calls_attempts_check") == (
        f"attempts BETWEEN 0 AND {welcome_calls.MAX_ATTEMPTS}"
    )


def test_only_the_reserved_key_makes_hail_pay() -> None:
    assert WELCOME_CALL_METADATA_PREFIX.endswith("_")
    assert welcome_calls.WELCOME_CALL_META.startswith(WELCOME_CALL_METADATA_PREFIX)
    assert welcome_calls.hail_pays({welcome_calls.WELCOME_CALL_META: "x"})
    # The website's own welcome call is billed: its source key is not enough.
    assert not welcome_calls.hail_pays({"source": "welcome"})
    assert not welcome_calls.hail_pays(None)


def test_dispatch_is_hails_own_call() -> None:
    meta = welcome_calls.dispatch_metadata(
        call_id=uuid.uuid4(),
        welcome_call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        from_e164="+14155550100",
        to_e164="+14155550123",
        prompt="instructions",
    )
    assert meta["org_name"] == "Hail"
    assert meta["tools"] == [] and meta["handover_targets"] == []
    assert meta["first_message"] is None and meta["ai_disclosure"] is True
    # A welcome call hangs up on voicemail: it ends no_answer and redials.
    assert meta["leave_voicemail"] is False
    assert meta["max_duration_seconds"] == welcome_calls.MAX_DURATION_SECONDS
    # The voicebot runs it on Hail's models, not the workspace's.
    assert welcome_calls.hail_pays(meta)
