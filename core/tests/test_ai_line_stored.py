"""Lines saved before the check (scripts/ops/check_ai_lines.py): every
agent and workspace line with no check answer is checked like a new line;
a passed line is stored as checked, a refused one is cleared, a failed
check leaves it, and a save in between wins."""

from __future__ import annotations

import json
import uuid

import pytest
from hailhq.core import ai_line_check
from hailhq.core.ai_line_check import (
    check_stored,
    store_result,
    unchecked_lines,
)
from hailhq.core.models import Agent, Organization, OrganizationCallSettings

HIDES_AI = "Hi, this is Sam's assistant calling for him."
TELLS_AI = "Hi, I'm an AI calling for {org}."
RECORDED = "Hi, I'm an AI calling for {org}. This call is recorded."


@pytest.fixture()
def model(monkeypatch: pytest.MonkeyPatch):
    """Says a line tells AI when it holds "AI", and tells recording when it
    holds "recorded"; a line in ``down`` fails the check."""
    down: set[str] = set()

    async def read_text(**kwargs):
        line = json.loads(kwargs["prompt"])["line"]
        if line in down:
            return None
        tells_ai = " AI " in f" {line} "
        tells_recording = "recorded" in line
        return {
            "reason": "x",
            "tells_ai": tells_ai,
            "ai_words": "AI" if tells_ai else "",
            "tells_recording": tells_recording,
            "recording_words": "recorded" if tells_recording else "",
        }

    monkeypatch.setattr(ai_line_check, "text_reader_configured", lambda: True)
    monkeypatch.setattr(ai_line_check, "read_text", read_text)
    return down


async def _org(session) -> uuid.UUID:
    org = uuid.uuid4()
    session.add(Organization(id=org, origin="human"))
    await session.flush()
    return org


async def _agent(session, org, line, flag=None) -> Agent:
    agent = Agent(
        organization_id=org,
        name=f"Agent {uuid.uuid4().hex[:8]}",
        system_prompt="Book appointments.",
        ai_disclosure_line=line,
        ai_disclosure_line_tells_recording=flag,
    )
    session.add(agent)
    await session.flush()
    return agent


async def test_only_lines_with_no_answer_are_read(async_session) -> None:
    org = await _org(async_session)
    old = await _agent(async_session, org, HIDES_AI)
    await _agent(async_session, org, TELLS_AI, flag=False)
    await _agent(async_session, org, None)
    await _agent(async_session, org, "   ")
    async_session.add(
        OrganizationCallSettings(organization_id=org, ai_disclosure_line=RECORDED)
    )
    await async_session.flush()
    found = {
        (s.owner, s.key, s.line)
        for s in await unchecked_lines(async_session)
        if s.organization_id == org
    }
    assert found == {("agent", old.id, HIDES_AI), ("workspace", org, RECORDED)}


async def test_passed_lines_are_kept_and_refused_ones_cleared(
    async_session, model
) -> None:
    org = await _org(async_session)
    hides = await _agent(async_session, org, HIDES_AI)
    # Stored before the API cleaned lines: a no-break space.
    tells = await _agent(async_session, org, "Hi,\u00a0I'm an AI assistant.")
    down = await _agent(async_session, org, TELLS_AI + " ")
    model.add(TELLS_AI)
    async_session.add(
        OrganizationCallSettings(organization_id=org, ai_disclosure_line=RECORDED)
    )
    await async_session.flush()
    stored = [
        s for s in await unchecked_lines(async_session) if s.organization_id == org
    ]
    results = {r.stored.key: r for r in await check_stored(stored)}
    assert results[hides.id].outcome == "cleared"
    assert results[hides.id].reason == "ai_line_hides_ai"
    assert results[tells.id].outcome == "passed"
    assert results[down.id].outcome == "retry"
    assert (results[org].outcome, results[org].tells_recording) == ("passed", True)

    changed = [await store_result(async_session, r) for r in results.values()]
    assert sorted(changed) == [False, True, True, True]
    for row in (hides, tells, down):
        await async_session.refresh(row)
    settings = await async_session.get(OrganizationCallSettings, org)
    await async_session.refresh(settings)
    assert (hides.ai_disclosure_line, hides.ai_disclosure_line_tells_recording) == (
        None,
        False,
    )
    assert (tells.ai_disclosure_line, tells.ai_disclosure_line_tells_recording) == (
        "Hi, I'm an AI assistant.",
        False,
    )
    assert (down.ai_disclosure_line, down.ai_disclosure_line_tells_recording) == (
        TELLS_AI + " ",
        None,
    )
    assert settings.ai_disclosure_line_tells_recording is True


async def test_a_save_in_between_wins(async_session, model) -> None:
    org = await _org(async_session)
    agent = await _agent(async_session, org, HIDES_AI)
    [stored] = [
        s for s in await unchecked_lines(async_session) if s.organization_id == org
    ]
    [result] = await check_stored([stored])
    assert result.outcome == "cleared"
    # The owner saves a new line while the check runs.
    agent.ai_disclosure_line = TELLS_AI
    agent.ai_disclosure_line_tells_recording = False
    await async_session.flush()
    assert await store_result(async_session, result) is False
    await async_session.refresh(agent)
    assert agent.ai_disclosure_line == TELLS_AI
