"""The voice and language check on agent saves and POST /calls.

The voice provider is mocked (``validate_voice_language``); the workspace's
house keys are set so the check has a provider to ask.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.core.config import settings
from hailhq.core.models import Agent, OrgProviderConfig
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key

_PROVIDER = "hailhq.core.voice_check.voice_found"


@pytest.fixture(autouse=True)
def house_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cartesia_api_key", "house-c")
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    monkeypatch.setattr(settings, "eleven_api_key", "")


@pytest.fixture()
async def org(async_session: AsyncSession):
    org_id, _key, plain = await insert_org_and_key(async_session)
    return org_id, {"Authorization": f"Bearer {plain}"}


def _provider(monkeypatch, outcome=True) -> AsyncMock:
    """The voice provider: True (has the voice), False (no such voice), or an
    exception (no answer)."""
    if isinstance(outcome, BaseException):
        check = AsyncMock(side_effect=outcome)
    else:
        check = AsyncMock(return_value=outcome)
    monkeypatch.setattr(_PROVIDER, check)
    return check


def _agent_body(**voice) -> dict:
    return {
        "name": "Front desk",
        "system_prompt": "Answer questions about opening hours.",
        "voice_config": voice,
    }


async def test_agent_create_with_a_voice_no_provider_has_422(
    client: httpx.AsyncClient, org, monkeypatch
) -> None:
    _, headers = org
    check = _provider(monkeypatch, False)
    r = await client.post(
        "/agents", json=_agent_body(voice_id="voice-1", language="fr"), headers=headers
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"][0]
    assert detail["loc"] == ["body", "voice_config", "voice_id"]
    assert detail["msg"] == "We could not find this voice. Pick another voice."
    check.assert_awaited_once_with("cartesia", "voice-1", "house-c")


async def test_agent_create_with_a_good_pair_201(
    client: httpx.AsyncClient, org, monkeypatch
) -> None:
    _, headers = org
    _provider(monkeypatch)
    r = await client.post(
        "/agents", json=_agent_body(voice_id="voice-1", language="fr"), headers=headers
    )
    assert r.status_code == 201, r.text


async def test_agent_create_when_the_provider_is_down_201(
    client: httpx.AsyncClient, org, monkeypatch
) -> None:
    _, headers = org
    _provider(monkeypatch, httpx.ConnectError("down"))
    r = await client.post(
        "/agents", json=_agent_body(voice_id="voice-1", language="fr"), headers=headers
    )
    assert r.status_code == 201, r.text


async def test_agent_update_with_a_bad_pair_422_and_unchanged_pair_asks_nothing(
    client: httpx.AsyncClient, org, monkeypatch
) -> None:
    _, headers = org
    _provider(monkeypatch)
    created = await client.post(
        "/agents", json=_agent_body(voice_id="voice-1", language="fr"), headers=headers
    )
    assert created.status_code == 201, created.text
    agent_id = created.json()["id"]

    check = _provider(monkeypatch, False)
    r = await client.patch(
        f"/agents/{agent_id}",
        json={"voice_config": {"voice_id": "voice-1", "language": "de"}},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "voice_config", "voice_id"]

    # Re-sending the saved pair (the console sends it on every save).
    check.reset_mock()
    r = await client.patch(
        f"/agents/{agent_id}",
        json={
            "name": "Reception",
            "voice_config": {"voice_id": "voice-1", "language": "fr"},
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    check.assert_not_awaited()


async def test_agent_save_with_a_workspace_provider_that_cannot_speak_it_422(
    client: httpx.AsyncClient, async_session: AsyncSession, org, monkeypatch
) -> None:
    org_id, headers = org
    check = _provider(monkeypatch)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="elevenlabs",
            params={},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()
    r = await client.post("/agents", json=_agent_body(language="th"), headers=headers)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"][0]
    assert detail["loc"] == ["body", "voice_config", "language"]
    assert "elevenlabs" not in detail["msg"].lower()
    assert "Thai" in detail["msg"]
    check.assert_not_awaited()


async def test_agent_with_a_voice_and_no_language_uses_the_workspace_language(
    client: httpx.AsyncClient, async_session: AsyncSession, org, monkeypatch
) -> None:
    org_id, headers = org
    check = _provider(monkeypatch, False)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="cartesia",
            params={"language": "ja"},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()
    r = await client.post(
        "/agents", json=_agent_body(voice_id="voice-1"), headers=headers
    )
    assert r.status_code == 422, r.text
    check.assert_awaited_once_with("cartesia", "voice-1", "house-c")


async def test_agent_save_with_a_workspace_model_that_cannot_speak_it_422(
    client: httpx.AsyncClient, async_session: AsyncSession, org, monkeypatch
) -> None:
    org_id, headers = org
    monkeypatch.setattr(settings, "cartesia_model_languages", {"custom": ["en"]})
    _provider(monkeypatch)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="cartesia",
            params={"model": "custom"},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()
    r = await client.post("/agents", json=_agent_body(language="fr"), headers=headers)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"][0]
    assert detail["loc"] == ["body", "voice_config", "language"]
    assert detail["msg"] == (
        "Your workspace's voice model cannot speak French. Pick another "
        "language, or change the model in Call settings, Advanced."
    )


async def test_agent_that_takes_no_calls_is_not_checked(
    client: httpx.AsyncClient, async_session: AsyncSession, org, monkeypatch
) -> None:
    org_id, headers = org
    check = _provider(monkeypatch, False)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="elevenlabs",
            params={},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()
    r = await client.post(
        "/agents",
        json={**_agent_body(voice_id="voice-1", language="th"), "voice_enabled": False},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    check.assert_not_awaited()


async def test_unchanged_voice_config_does_not_block_an_unrelated_edit(
    client: httpx.AsyncClient, async_session: AsyncSession, org, monkeypatch
) -> None:
    org_id, headers = org
    _provider(monkeypatch)
    created = await client.post(
        "/agents", json=_agent_body(language="th"), headers=headers
    )
    assert created.status_code == 201, created.text
    # The workspace then picks a voice provider that cannot speak Thai.
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="elevenlabs",
            params={},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()
    r = await client.patch(
        f"/agents/{created.json()['id']}",
        json={"name": "Reception", "voice_config": {"language": "th"}},
        headers=headers,
    )
    assert r.status_code == 200, r.text


async def test_turning_calls_on_checks_the_saved_voice(
    client: httpx.AsyncClient, org, monkeypatch
) -> None:
    _, headers = org
    _provider(monkeypatch)
    created = await client.post(
        "/agents",
        json={**_agent_body(voice_id="voice-1", language="fr"), "voice_enabled": False},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    check = _provider(monkeypatch, False)
    r = await client.patch(
        f"/agents/{created.json()['id']}",
        json={"voice_enabled": True},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "voice_config", "voice_id"]
    check.assert_awaited_once()


async def test_legacy_voice_keys_do_not_block_an_unrelated_edit(
    client: httpx.AsyncClient, async_session: AsyncSession, org, monkeypatch
) -> None:
    org_id, headers = org
    check = _provider(monkeypatch, False)
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Answer questions about opening hours.",
        voice_config={"voice_id": "voice-1", "language": "th", "retired_setting": 1},
    )
    async_session.add(agent)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="elevenlabs",
            params={},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()
    r = await client.patch(
        f"/agents/{agent.id}",
        json={
            "name": "Reception",
            "voice_config": {"voice_id": "voice-1", "language": "th"},
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    check.assert_not_awaited()


async def _saved_agent(async_session: AsyncSession, org_id) -> Agent:
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Answer questions about opening hours.",
        voice_config={"voice_id": "voice-1", "language": "fr"},
    )
    async_session.add(agent)
    await async_session.commit()
    return agent


async def _place(client, headers, **fields) -> httpx.Response:
    return await client.post(
        "/calls",
        json={"to": "+14155559999", "recipient_consent": True, **fields},
        headers=headers,
    )


async def test_call_keeping_the_agent_pair_asks_no_provider(
    client, async_session, org, monkeypatch, livekit_mock, add_phone_number
) -> None:
    org_id, headers = org
    await add_phone_number(async_session, org_id)
    agent = await _saved_agent(async_session, org_id)
    check = _provider(monkeypatch, False)
    r = await _place(client, headers, agent_id=str(agent.id))
    assert r.status_code == 201, r.text
    r = await _place(
        client, headers, agent_id=str(agent.id), voice_config={"language": "fr"}
    )
    assert r.status_code == 201, r.text
    check.assert_not_awaited()


async def test_call_changing_the_language_checks_the_voice_422(
    client, async_session, org, monkeypatch, livekit_mock, add_phone_number
) -> None:
    org_id, headers = org
    await add_phone_number(async_session, org_id)
    agent = await _saved_agent(async_session, org_id)
    check = _provider(monkeypatch, False)
    r = await _place(
        client, headers, agent_id=str(agent.id), voice_config={"language": "de"}
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "voice_config", "voice_id"]
    check.assert_awaited_once_with("cartesia", "voice-1", "house-c")
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_call_without_agent_naming_both_is_checked(
    client, async_session, org, monkeypatch, livekit_mock, add_phone_number
) -> None:
    org_id, headers = org
    await add_phone_number(async_session, org_id)
    _provider(monkeypatch, False)
    r = await _place(
        client,
        headers,
        system_prompt="hi",
        voice_config={"voice_id": "voice-1", "language": "de"},
    )
    assert r.status_code == 422, r.text


async def test_call_with_a_changed_voice_when_the_provider_is_down_201(
    client, async_session, org, monkeypatch, livekit_mock, add_phone_number
) -> None:
    org_id, headers = org
    await add_phone_number(async_session, org_id)
    agent = await _saved_agent(async_session, org_id)
    check = _provider(monkeypatch, httpx.ConnectError("down"))
    r = await _place(
        client, headers, agent_id=str(agent.id), voice_config={"voice_id": "voice-2"}
    )
    assert r.status_code == 201, r.text
    check.assert_awaited_once()
