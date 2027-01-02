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
    # Hail's own call stays in its one language.
    assert meta["follow_caller_language"] is False
    # The voicebot runs it on Hail's models, not the workspace's.
    assert welcome_calls.hail_pays(meta)


def test_a_sample_agent_step_is_framed_like_a_call_to_the_business() -> None:
    meta = welcome_calls.dispatch_metadata(
        call_id=uuid.uuid4(),
        welcome_call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        from_e164="+14155550100",
        to_e164="+14155550123",
        prompt="instructions",
        step="agent",
        handover_targets=[{"contact_id": "c", "label": "Sam", "note": ""}],
    )
    assert meta["direction"] == "outbound"
    assert welcome_calls.prompt_direction(meta) == "inbound"
    assert welcome_calls.sample_step(meta) == "agent"
    assert meta["tools"] == ["transfer_call"] and meta["agent_id"] is None
    assert welcome_calls.hail_pays(meta)
    for step in ("caller", "passed"):
        other = {**meta, welcome_calls.SAMPLE_STEP_META: step}
        assert welcome_calls.prompt_direction(other) == "outbound"
    assert welcome_calls.prompt_direction({"direction": "inbound"}) == "inbound"
    assert welcome_calls.sample_step({welcome_calls.SAMPLE_STEP_META: "x"}) is None
    assert welcome_calls.SAMPLE_STEP_META.startswith(WELCOME_CALL_METADATA_PREFIX)


def test_sample_steps_per_setup() -> None:
    assert welcome_calls.sample_steps("ai", False) == ["agent"]
    assert welcome_calls.sample_steps("ai", True) == ["agent", "passed"]
    assert welcome_calls.sample_steps("phone_first", False) == ["caller", "agent"]
    assert welcome_calls.sample_steps("phone", False) == ["caller"]
    assert welcome_calls.sample_steps(None, False) == []


def test_the_passed_call_opens_from_what_happened() -> None:
    from hailhq.core.prompts import sample_caller_instructions

    business = "Northgate Dental, a family dental clinic."
    plain = sample_caller_instructions(business)
    earlier = "Person: Can I move my cleaning?\nAgent: Let me pass you on."
    went_on = sample_caller_instructions(business, passed=True, earlier=earlier)
    fresh = sample_caller_instructions(business, passed=True)
    assert went_on.startswith(plain) and "move my cleaning" in went_on
    claim = "Say you asked for a person only if you did"
    assert claim in went_on
    # No pass on the agent call: a request of its own, nothing claimed.
    assert fresh.startswith(plain) and fresh != plain
    assert claim not in fresh and "move my cleaning" not in fresh
    assert "never say" in fresh.lower()


def test_the_test_customer_fits_what_the_agent_does() -> None:
    from hailhq.core.prompts import sample_caller_instructions

    agent = sample_caller_instructions("Qualify leads for a solar installer.")
    assert "the AI agent described below" in agent
    # A number with no AI has no agent to speak of.
    plain = sample_caller_instructions("Northgate Dental", has_agent=False)
    assert "AI agent" not in plain and "Northgate Dental" in plain
