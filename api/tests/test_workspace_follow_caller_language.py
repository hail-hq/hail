"""The workspace switch for calls without an agent: off until the console
turns it on, read back with the other call settings."""

from __future__ import annotations

import json
import uuid

import httpx
from hailhq.core.models import OrganizationCallSettings
from sqlalchemy.ext.asyncio import AsyncSession

from .test_internal_dsar import _signed, internal_secret_set  # noqa: F401


async def test_the_console_turns_the_workspace_switch_on_and_off(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    internal_secret_set,  # noqa: F811
) -> None:
    org_id = uuid.uuid4()
    base = f"/internal/orgs/{org_id}/call-settings"
    path = f"{base}/follow-caller-language"

    async def get() -> dict:
        r = await client.get(base, headers=_signed(b""))
        assert r.status_code == 200, r.text
        return r.json()

    async def put(value) -> httpx.Response:
        body = json.dumps({"follow_caller_language": value}).encode()
        return await client.put(path, content=body, headers=_signed(body))

    assert (await get())["follow_caller_language"] is False
    unsigned = await client.put(path, json={"follow_caller_language": True})
    assert unsigned.status_code == 401
    assert (await put(None)).status_code == 422

    r = await put(True)
    assert r.status_code == 200, r.text
    assert r.json() == {"follow_caller_language": True}
    assert (await get())["follow_caller_language"] is True

    r = await put(False)
    assert r.status_code == 200, r.text
    row = await async_session.get(OrganizationCallSettings, org_id)
    await async_session.refresh(row)
    assert row.follow_caller_language is False
    assert (await get())["follow_caller_language"] is False


async def test_saving_the_switch_keeps_the_other_call_settings(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    internal_secret_set,  # noqa: F811
) -> None:
    org_id = uuid.uuid4()
    async_session.add(
        OrganizationCallSettings(
            organization_id=org_id,
            max_duration_seconds=600,
            ai_disclosure_line="AI for {org}.",
        )
    )
    await async_session.commit()
    body = json.dumps({"follow_caller_language": True}).encode()
    r = await client.put(
        f"/internal/orgs/{org_id}/call-settings/follow-caller-language",
        content=body,
        headers=_signed(body),
    )
    assert r.status_code == 200, r.text
    row = await async_session.get(OrganizationCallSettings, org_id)
    await async_session.refresh(row)
    assert row.follow_caller_language is True
    assert row.max_duration_seconds == 600
    assert row.ai_disclosure_line == "AI for {org}."
