"""A custom AI line is checked when it is saved: on an agent (POST and
PATCH /agents, so the console, MCP and the API all go through it) and as the
workspace line (the console's internal route)."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from hailhq.api.routes.agents import flag_to_store
from hailhq.core import ai_line_check
from hailhq.core.ai_line_check import (
    REFUSED_MARKUP,
    REFUSED_MIXED_SCRIPT,
    REFUSED_NO_AI,
    REFUSED_UNCHECKED,
)
from hailhq.core.models import Agent, OrganizationCallSettings
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key
from .test_internal_dsar import _signed, internal_secret_set  # noqa: F401

HIDES_AI = "Hi, this is Sam's assistant calling for him."
TELLS_AI = "Hi, this is an AI assistant for {org}."


@pytest.fixture()
async def org(async_session: AsyncSession):
    org_id, _key, plain = await insert_org_and_key(async_session)
    return org_id, {"Authorization": f"Bearer {plain}"}


@pytest.fixture()
def model(monkeypatch: pytest.MonkeyPatch):
    """The text model: says a line tells AI when it holds "AI", and tells
    recording when it holds "recorded"; True in ``down`` makes every check
    fail."""
    lines: list[str] = []
    down: list[bool] = [False]

    async def read_text(**kwargs):
        line = json.loads(kwargs["prompt"])["line"]
        lines.append(line)
        if down[0]:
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
    return lines, down


def _agent(line: str | None = None) -> dict:
    body: dict = {"name": "Front desk", "system_prompt": "Book appointments."}
    if line is not None:
        body["ai_disclosure_line"] = line
    return body


async def test_an_agent_line_that_hides_the_ai_is_refused(
    client: httpx.AsyncClient, org, model
) -> None:
    _org_id, headers = org
    r = await client.post("/agents", json=_agent(HIDES_AI), headers=headers)
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == REFUSED_NO_AI
    assert r.json()["detail"][0]["loc"] == ["body", "ai_disclosure_line"]
    assert (await client.get("/agents", headers=headers)).json()["items"] == []

    r = await client.post("/agents", json=_agent(TELLS_AI), headers=headers)
    assert r.status_code == 201, r.text
    agent = r.json()

    r = await client.patch(
        f"/agents/{agent['id']}",
        json={"ai_disclosure_line": HIDES_AI, "name": "Renamed"},
        headers=headers,
    )
    assert r.status_code == 422
    got = (await client.get(f"/agents/{agent['id']}", headers=headers)).json()
    # Nothing in the refused request was saved.
    assert got["ai_disclosure_line"] == TELLS_AI
    assert got["name"] == "Front desk"


async def test_unchanged_or_cleared_agent_lines_skip_the_check(
    client: httpx.AsyncClient, org, model
) -> None:
    lines, _down = model
    _org_id, headers = org
    agent = (
        await client.post("/agents", json=_agent(TELLS_AI), headers=headers)
    ).json()
    assert lines == [TELLS_AI]
    for body in ({"ai_disclosure_line": TELLS_AI}, {"ai_disclosure_line": None}):
        r = await client.patch(f"/agents/{agent['id']}", json=body, headers=headers)
        assert r.status_code == 200, r.text
    other = _agent() | {"name": "Second desk"}
    assert (
        await client.post("/agents", json=other, headers=headers)
    ).status_code == 201
    assert lines == [TELLS_AI]


async def test_a_failed_check_keeps_the_old_line(
    client: httpx.AsyncClient, org, model
) -> None:
    _lines, down = model
    _org_id, headers = org
    agent = (
        await client.post("/agents", json=_agent(TELLS_AI), headers=headers)
    ).json()
    down[0] = True
    r = await client.patch(
        f"/agents/{agent['id']}",
        json={"ai_disclosure_line": "You are talking to an AI for {org}."},
        headers=headers,
    )
    assert r.status_code == 503
    assert r.json()["detail"] == REFUSED_UNCHECKED
    got = (await client.get(f"/agents/{agent['id']}", headers=headers)).json()
    assert got["ai_disclosure_line"] == TELLS_AI


async def test_the_workspace_line_is_checked(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    internal_secret_set,  # noqa: F811
    model,
) -> None:
    org_id = uuid.uuid4()
    path = f"/internal/orgs/{org_id}/call-settings/ai-disclosure-line"

    async def put(line: str | None) -> httpx.Response:
        body = json.dumps({"line": line}).encode()
        return await client.put(path, content=body, headers=_signed(body))

    assert (await client.put(path, json={"line": TELLS_AI})).status_code == 401

    r = await put(HIDES_AI)
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == REFUSED_NO_AI
    assert await async_session.get(OrganizationCallSettings, org_id) is None

    r = await put(f"  {TELLS_AI} ")
    assert r.status_code == 200, r.text
    assert r.json() == {"ai_disclosure_line": TELLS_AI}

    r = await put("   ")
    assert r.status_code == 200
    assert r.json() == {"ai_disclosure_line": None}
    row = await async_session.get(OrganizationCallSettings, org_id)
    await async_session.refresh(row)
    assert row.ai_disclosure_line is None


TELLS_RECORDING = "Hi, I'm an AI calling for {org}. This call is recorded."


async def test_an_agent_line_keeps_whether_it_tells_recording(
    client: httpx.AsyncClient, async_session: AsyncSession, org, model
) -> None:
    lines, _down = model
    _org_id, headers = org
    agent = (
        await client.post("/agents", json=_agent(TELLS_RECORDING), headers=headers)
    ).json()

    async def flag() -> bool:
        row = await async_session.get(Agent, uuid.UUID(agent["id"]))
        await async_session.refresh(row)
        return row.ai_disclosure_line_tells_recording

    assert await flag() is True
    # The same line again is not sent to the model and keeps its answer.
    r = await client.patch(
        f"/agents/{agent['id']}",
        json={"ai_disclosure_line": TELLS_RECORDING, "name": "Renamed"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert lines == [TELLS_RECORDING]
    assert await flag() is True
    r = await client.patch(
        f"/agents/{agent['id']}", json={"ai_disclosure_line": TELLS_AI}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert await flag() is False
    await client.patch(
        f"/agents/{agent['id']}",
        json={"ai_disclosure_line": TELLS_RECORDING},
        headers=headers,
    )
    assert await flag() is True
    # Clearing the line clears the flag.
    await client.patch(
        f"/agents/{agent['id']}", json={"ai_disclosure_line": None}, headers=headers
    )
    assert await flag() is False


async def test_the_workspace_line_keeps_whether_it_tells_recording(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    internal_secret_set,  # noqa: F811
    model,
) -> None:
    lines, _down = model
    org_id = uuid.uuid4()
    path = f"/internal/orgs/{org_id}/call-settings/ai-disclosure-line"

    async def put(line: str | None) -> bool:
        body = json.dumps({"line": line}).encode()
        r = await client.put(path, content=body, headers=_signed(body))
        assert r.status_code == 200, r.text
        row = await async_session.get(OrganizationCallSettings, org_id)
        await async_session.refresh(row)
        return row.ai_disclosure_line_tells_recording

    assert await put(TELLS_RECORDING) is True
    assert await put(TELLS_RECORDING) is True
    assert lines == [TELLS_RECORDING]
    assert await put(TELLS_AI) is False
    assert await put(TELLS_RECORDING) is True
    assert await put(None) is False


async def test_a_line_saved_before_the_check_learns_its_flag_on_next_save(
    client: httpx.AsyncClient, async_session: AsyncSession, org, model
) -> None:
    """Rows from before the check hold NULL: the next save checks the
    unchanged line like a new one."""
    org_id, headers = org
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Book appointments.",
        ai_disclosure_line=TELLS_RECORDING,
    )
    async_session.add(agent)
    await async_session.commit()
    assert agent.ai_disclosure_line_tells_recording is None
    r = await client.patch(
        f"/agents/{agent.id}",
        json={"ai_disclosure_line": TELLS_RECORDING, "name": "Renamed"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    await async_session.refresh(agent)
    assert agent.ai_disclosure_line_tells_recording is True


async def test_a_line_saved_before_the_check_that_hides_the_ai_is_refused(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org,
    model,
    internal_secret_set,  # noqa: F811
) -> None:
    """An old line that says no AI is refused on its next save, though it is
    sent unchanged, on an agent and as the workspace line. It stays stored
    until it is changed (the ops script clears such lines)."""
    org_id, headers = org
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Book appointments.",
        ai_disclosure_line=HIDES_AI,
    )
    async_session.add(agent)
    async_session.add(
        OrganizationCallSettings(organization_id=org_id, ai_disclosure_line=HIDES_AI)
    )
    await async_session.commit()
    r = await client.patch(
        f"/agents/{agent.id}",
        json={"ai_disclosure_line": HIDES_AI, "name": "Renamed"},
        headers=headers,
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == REFUSED_NO_AI
    body = json.dumps({"line": HIDES_AI}).encode()
    r = await client.put(
        f"/internal/orgs/{org_id}/call-settings/ai-disclosure-line",
        content=body,
        headers=_signed(body),
    )
    assert r.status_code == 422
    await async_session.refresh(agent)
    assert (agent.name, agent.ai_disclosure_line_tells_recording) == (
        "Front desk",
        None,
    )


async def test_markup_the_voicebot_cuts_is_refused(
    client: httpx.AsyncClient, org, model
) -> None:
    lines, _down = model
    _org_id, headers = org
    body = _agent("Hi, I'm an AI for {org}.\n```\nThis call is recorded.")
    r = await client.post("/agents", json=body, headers=headers)
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == REFUSED_MARKUP
    assert lines == []


async def test_a_line_is_checked_and_stored_as_it_is_spoken(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    internal_secret_set,  # noqa: F811
    org,
    model,
) -> None:
    lines, _down = model
    _org_id, headers = org
    # A zero-width joiner and a full-width letter: the model reads, and the
    # agent stores, the line the voice says.
    hidden = "Hi, this is an A\u200d\uff29 assistant for {org}."
    r = await client.post("/agents", json=_agent(hidden), headers=headers)
    assert r.status_code == 201, r.text
    assert r.json()["ai_disclosure_line"] == TELLS_AI
    assert lines == [TELLS_AI]

    org_id = uuid.uuid4()
    path = f"/internal/orgs/{org_id}/call-settings/ai-disclosure-line"
    body = json.dumps({"line": hidden}).encode()
    r = await client.put(path, content=body, headers=_signed(body))
    assert r.status_code == 200, r.text
    row = await async_session.get(OrganizationCallSettings, org_id)
    assert row.ai_disclosure_line == TELLS_AI


async def test_a_word_that_mixes_scripts_is_refused(
    client: httpx.AsyncClient, org, model
) -> None:
    lines, _down = model
    _org_id, headers = org
    # A Cyrillic "А" in "AI".
    body = _agent("Hi, this is an \u0410I assistant for {org}.")
    r = await client.post("/agents", json=body, headers=headers)
    assert r.status_code == 422
    assert r.json()["detail"][0]["msg"] == REFUSED_MIXED_SCRIPT
    assert lines == []


@pytest.mark.parametrize(
    ("answer", "line", "stored", "flag"),
    [
        (True, "A", "B", True),
        (False, "A", "A", False),
        # Unchanged and still stored: keep the stored flag.
        (None, " A ", "A", None),
        # The stored line changed between the read and the lock: the kept
        # flag would belong to another line.
        (None, "A", "B", False),
        (None, None, None, None),
    ],
)
def test_the_flag_written_matches_the_line_stored(answer, line, stored, flag) -> None:
    assert flag_to_store(answer, line, stored) is flag


async def test_an_agent_deleted_during_the_check_gives_404(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org,
    model,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _org_id, headers = org
    agent = (await client.post("/agents", json=_agent(), headers=headers)).json()
    checked = ai_line_check.read_text

    async def delete_then_answer(**kwargs):
        row = await async_session.get(Agent, uuid.UUID(agent["id"]))
        await async_session.delete(row)
        await async_session.commit()
        return await checked(**kwargs)

    monkeypatch.setattr(ai_line_check, "read_text", delete_then_answer)
    r = await client.patch(
        f"/agents/{agent['id']}",
        json={"ai_disclosure_line": "Hi, I'm an AI from {org}."},
        headers=headers,
    )
    assert r.status_code == 404, r.text
