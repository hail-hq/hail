"""End-to-end client tests for the email inbox surface."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import respx
from hail import Client, EmailInboxResponse

DOMAIN_ID = str(uuid4())
INBOX_ID = str(uuid4())


def _inbox(**over) -> dict:
    return {
        "id": INBOX_ID,
        "email_domain_id": DOMAIN_ID,
        "name": "support",
        "address": "northgate+support@mail.hail.so",
        "agent_id": None,
        "agent_scope": "members",
        "created_at": "2026-12-01T00:00:00Z",
        **over,
    }


@respx.mock
async def test_list(base_url: str, api_key: str) -> None:
    respx.get(f"{base_url}/email-domains/{DOMAIN_ID}/inboxes").mock(
        return_value=httpx.Response(200, json={"items": [_inbox()]})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        listed = await c.email_inboxes.list(DOMAIN_ID)
    assert [i.address for i in listed.items] == ["northgate+support@mail.hail.so"]


@respx.mock
async def test_create_sends_only_what_was_given(base_url: str, api_key: str) -> None:
    agent = str(uuid4())
    route = respx.post(f"{base_url}/email-domains/{DOMAIN_ID}/inboxes").mock(
        return_value=httpx.Response(201, json=_inbox(agent_id=agent))
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        inbox = await c.email_inboxes.create(DOMAIN_ID, name="support", agent_id=agent)
    assert isinstance(inbox, EmailInboxResponse)
    assert str(inbox.agent_id) == agent
    assert json.loads(route.calls.last.request.content) == {
        "name": "support",
        "agent_id": agent,
    }


@respx.mock
async def test_update_clears_the_agent(base_url: str, api_key: str) -> None:
    route = respx.patch(f"{base_url}/email-inboxes/{INBOX_ID}").mock(
        return_value=httpx.Response(200, json=_inbox())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.email_inboxes.update(INBOX_ID, clear_agent=True, agent_scope="anyone")
        with pytest.raises(ValueError):
            await c.email_inboxes.update(
                INBOX_ID, agent_id=str(uuid4()), clear_agent=True
            )
    assert json.loads(route.calls.last.request.content) == {
        "agent_id": None,
        "agent_scope": "anyone",
    }


@respx.mock
async def test_delete(base_url: str, api_key: str) -> None:
    route = respx.delete(f"{base_url}/email-inboxes/{INBOX_ID}").mock(
        return_value=httpx.Response(204)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.email_inboxes.delete(INBOX_ID)
    assert route.call_count == 1
