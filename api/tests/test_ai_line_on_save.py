"""A custom AI line is checked when it is saved: on an agent (POST and
PATCH /agents, so the console, MCP and the API all go through it) and as the
workspace line (the console's internal route)."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from hailhq.core import ai_line_check
from hailhq.core.ai_line_check import REFUSED_NO_AI, REFUSED_UNCHECKED
from hailhq.core.models import OrganizationCallSettings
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
    """The text model: says a line tells AI when it holds "AI"; None in
    ``down`` makes every check fail."""
    lines: list[str] = []
    down: list[bool] = [False]

    async def read_text(**kwargs):
        line = json.loads(kwargs["prompt"])["line"]
        lines.append(line)
        if down[0]:
            return None
        return {"reason": "x", "tells_ai": " AI " in f" {line} "}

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
