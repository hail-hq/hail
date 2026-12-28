"""Agents CRUD and number routing (PATCH /numbers/{id})."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.api.routes.numbers import NOT_CONFIGURED
from hailhq.core import carrier_routing, handover, voice_catalog
from hailhq.core.agent_tools.registry import call_tools, unlisted_tool_names
from hailhq.core.config import settings
from hailhq.core.handover import UNCHECKED_PHONE
from hailhq.core.models import (
    AuditLog,
    EmailDomain,
    OrgProviderConfig,
    PhoneCheck,
    PhoneNumber,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key


async def _stored_messaging_sid(session, number_id) -> str | None:
    """The number's messaging service id, read from the DB: the public API
    no longer returns it."""
    from uuid import UUID as _UUID

    from hailhq.core.models import PhoneNumber as _PhoneNumber
    from sqlalchemy import select as _select

    return (
        await session.execute(
            _select(_PhoneNumber.messaging_service_sid)
            .where(_PhoneNumber.id == _UUID(str(number_id)))
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.fixture()
async def org(async_session: AsyncSession):
    org_id, _key, plain = await insert_org_and_key(async_session)
    return org_id, {"Authorization": f"Bearer {plain}"}


@pytest.fixture()
def inbound_hooks(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    """Twilio inbound configured, carrier hooks mocked."""
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in_tw")
    attach, detach = AsyncMock(), AsyncMock()
    monkeypatch.setitem(
        carrier_routing.CARRIERS,
        "twilio",
        dataclasses.replace(
            carrier_routing.CARRIERS["twilio"],
            attach_inbound=attach,
            detach_inbound=detach,
        ),
    )
    return {"attach": attach, "detach": detach}


async def test_recording_override_can_return_to_workspace_default(client, org):
    _, headers = org
    created = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "name": "Front desk",
            "system_prompt": "Help the caller.",
            "recording_enabled": False,
        },
    )
    assert created.status_code == 201
    agent = created.json()
    assert agent["recording_enabled"] is False
    updated = await client.patch(
        f"/v1/agents/{agent['id']}", headers=headers, json={"recording_enabled": None}
    )
    assert updated.status_code == 200
    assert updated.json()["recording_enabled"] is None


async def _seed_number(
    session: AsyncSession, org_id: uuid.UUID, capabilities=("voice", "sms")
) -> PhoneNumber:
    pn = PhoneNumber(
        organization_id=org_id,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        capabilities=list(capabilities),
        provider="twilio",
        provider_resource_id="PN_test",
        provisioning_state="active",
    )
    session.add(pn)
    await session.commit()
    await session.refresh(pn)
    return pn


def _remove_livekit_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``get_livekit_optional`` return None, as on a server with no
    LiveKit settings."""
    from hailhq.api.main import app
    from hailhq.api.routes import calls as calls_routes

    app.dependency_overrides.pop(calls_routes.get_livekit_optional, None)
    monkeypatch.setattr(calls_routes, "_livekit_singleton", None)
    for name in ("livekit_url", "livekit_api_key", "livekit_api_secret"):
        monkeypatch.setattr(settings, name, "")
    for name in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        monkeypatch.delenv(name, raising=False)


async def _create_agent(client: httpx.AsyncClient, headers, name="Front desk") -> dict:
    r = await client.post(
        "/agents",
        json={
            "name": name,
            "system_prompt": "Book appointments.",
            "first_message": "Hi.",
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_calls_follow_the_callers_language_until_turned_off(
    client: httpx.AsyncClient, org
) -> None:
    """On by default; false turns it off; a PATCH that leaves it out or
    sends null keeps it."""
    _org_id, headers = org
    created = await _create_agent(client, headers)
    assert created["follow_caller_language"] is True
    url = f"/agents/{created['id']}"
    off = await client.patch(
        url, json={"follow_caller_language": False}, headers=headers
    )
    assert off.status_code == 200, off.text
    assert off.json()["follow_caller_language"] is False
    for body in ({"name": "Renamed"}, {"follow_caller_language": None}):
        kept = await client.patch(url, json=body, headers=headers)
        assert kept.status_code == 200, kept.text
        assert kept.json()["follow_caller_language"] is False
    on = await client.patch(url, json={"follow_caller_language": True}, headers=headers)
    assert on.json()["follow_caller_language"] is True
    made_off = await client.post(
        "/agents",
        json={
            "name": "One language",
            "system_prompt": "Book appointments.",
            "follow_caller_language": False,
        },
        headers=headers,
    )
    assert made_off.status_code == 201, made_off.text
    assert made_off.json()["follow_caller_language"] is False


async def test_crud_round_trip(client: httpx.AsyncClient, org) -> None:
    _org_id, headers = org
    created = await _create_agent(client, headers)
    assert created["ai_disclosure"] is True
    assert created["status"] == "live"
    assert created["voice_config"]["tts"] == "cartesia"

    listed = (await client.get("/agents", headers=headers)).json()
    assert [a["id"] for a in listed["items"]] == [created["id"]]

    got = await client.get(f"/agents/{created['id']}", headers=headers)
    assert got.status_code == 200
    assert got.json()["name"] == "Front desk"

    patched = await client.patch(
        f"/agents/{created['id']}",
        json={
            "first_message": None,
            "status": "paused",
            "ai_disclosure_line": "AI for {org}.",
        },
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["first_message"] is None
    assert patched.json()["status"] == "paused"
    assert patched.json()["ai_disclosure_line"] == "AI for {org}."

    deleted = await client.delete(f"/agents/{created['id']}", headers=headers)
    assert deleted.status_code == 204
    assert (
        await client.get(f"/agents/{created['id']}", headers=headers)
    ).status_code == 404


async def test_duplicate_name_conflicts(client: httpx.AsyncClient, org) -> None:
    _org_id, headers = org
    await _create_agent(client, headers)
    r = await client.post(
        "/agents", json={"name": "Front desk", "system_prompt": "x"}, headers=headers
    )
    assert r.status_code == 409


async def test_agents_are_org_scoped(
    client: httpx.AsyncClient, org, async_session: AsyncSession
) -> None:
    _org_id, headers = org
    created = await _create_agent(client, headers)
    _other, _k, other_plain = await insert_org_and_key(
        async_session, org_slug="other", org_name="Other"
    )
    other_headers = {"Authorization": f"Bearer {other_plain}"}
    assert (
        await client.get(f"/agents/{created['id']}", headers=other_headers)
    ).status_code == 404
    assert (await client.get("/agents", headers=other_headers)).json()["items"] == []


async def test_route_number_registers_and_unregisters(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
    livekit_mock,
    inbound_hooks,
) -> None:
    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)

    r = await client.patch(
        f"/numbers/{number.id}",
        json={"voice_agent_id": agent["id"], "sms_agent_id": agent["id"]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["voice_agent_id"] == agent["id"]
    assert body["sms_agent_id"] == agent["id"]
    assert body["inbound_registered"] is True
    inbound_hooks["attach"].assert_awaited_once_with("PN_test", "+14155550100")
    livekit_mock.add_inbound_number.assert_awaited_once_with("ST_in_tw", "+14155550100")

    # Same agent again: nothing re-registered (Review Focus 3).
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200
    assert inbound_hooks["attach"].await_count == 1
    assert livekit_mock.add_inbound_number.await_count == 1

    # Detach calls only; texts keep their agent.
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_agent_id"] is None
    assert r.json()["sms_agent_id"] == agent["id"]
    assert r.json()["inbound_registered"] is False
    livekit_mock.remove_inbound_number.assert_awaited_once_with(
        "ST_in_tw", "+14155550100"
    )
    inbound_hooks["detach"].assert_awaited_once()


async def test_route_number_validates_capability_and_agent(
    client: httpx.AsyncClient, org, async_session: AsyncSession, inbound_hooks
) -> None:
    org_id, headers = org
    agent = await _create_agent(client, headers)
    voice_only = await _seed_number(async_session, org_id, capabilities=("voice",))

    r = await client.patch(
        f"/numbers/{voice_only.id}", json={"sms_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 422
    r = await client.patch(
        f"/numbers/{voice_only.id}",
        json={"voice_agent_id": str(uuid.uuid4())},
        headers=headers,
    )
    assert r.status_code == 404
    r = await client.patch(f"/numbers/{voice_only.id}", json={}, headers=headers)
    assert r.status_code == 422
    inbound_hooks["attach"].assert_not_awaited()


async def test_route_number_unconfigured_carrier_is_503(
    client: httpx.AsyncClient, org, async_session: AsyncSession, monkeypatch
) -> None:
    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "")
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "")
    r = await client.patch(
        f"/numbers/{number_id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 503
    async_session.expire_all()
    row = await async_session.get(PhoneNumber, number_id)
    assert row.voice_agent_id is None
    assert row.inbound_registered_at is None


async def test_delete_agent_detaches_numbers(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
    livekit_mock,
    inbound_hooks,
) -> None:
    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    r = await client.patch(
        f"/numbers/{number_id}",
        json={"voice_agent_id": agent["id"], "sms_agent_id": agent["id"]},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    r = await client.delete(f"/agents/{agent['id']}", headers=headers)
    assert r.status_code == 204
    livekit_mock.remove_inbound_number.assert_awaited_once()
    inbound_hooks["detach"].assert_awaited_once()
    async_session.expire_all()
    row = await async_session.get(PhoneNumber, number_id)
    assert row.voice_agent_id is None
    assert row.sms_agent_id is None
    assert row.inbound_registered_at is None


async def test_delete_agent_records_the_email_route(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
) -> None:
    org_id, headers = org
    agent = await _create_agent(client, headers)
    domain = EmailDomain(
        organization_id=org_id,
        kind="hail_mail",
        domain="amber-heron-42+acme@mail.hail.so",
        local_prefix_workspace="amber-heron-42",
        local_prefix_name="acme",
        provider="ses",
        email_agent_id=uuid.UUID(agent["id"]),
    )
    async_session.add(domain)
    await async_session.commit()

    r = await client.delete(f"/agents/{agent['id']}", headers=headers)
    assert r.status_code == 204
    log = (
        await async_session.execute(
            select(AuditLog).where(
                AuditLog.organization_id == org_id,
                AuditLog.action == "agent.delete",
            )
        )
    ).scalar_one()
    assert log.payload["email_routes_detached"] == 1
    await async_session.refresh(domain)
    assert domain.email_agent_id is None


async def test_release_unregisters_first(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
    livekit_mock,
    inbound_hooks,
    voice_provider_mock,
) -> None:
    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    r = await client.delete(f"/numbers/{number.id}", headers=headers)
    assert r.status_code == 204, r.text
    livekit_mock.remove_inbound_number.assert_awaited_once()
    inbound_hooks["detach"].assert_awaited_once()
    voice_provider_mock.release_number.assert_awaited_once_with("PN_test")


async def test_unknown_tools_are_rejected_on_create_and_update(client, org) -> None:
    _org_id, headers = org
    r = await client.post(
        "/agents",
        json={
            "name": "x",
            "system_prompt": "y",
            "tools": ["end_call", "launch_rockets"],
        },
        headers=headers,
    )
    assert r.status_code == 422
    assert "launch_rockets" in r.text
    created = await _create_agent(client, headers)
    r = await client.patch(
        f"/agents/{created['id']}", json={"tools": ["nope"]}, headers=headers
    )
    assert r.status_code == 422
    r = await client.patch(
        f"/agents/{created['id']}", json={"tools": ["end_call"]}, headers=headers
    )
    assert r.status_code == 200


async def test_tools_every_call_keeps_are_accepted_in_a_tools_list(client, org) -> None:
    """The docs name them as tools every call keeps: naming them is not an
    error, and changes nothing: they are not stored."""

    _org_id, headers = org
    every_call = [t.name for t in call_tools() if t.on_every_call]
    unlisted = unlisted_tool_names()
    assert {"wait_for_other_party", "hail_settings_help"} <= unlisted
    assert "wait_for_other_party" in every_call
    r = await client.post(
        "/agents",
        json={"name": "x", "system_prompt": "y", "tools": every_call},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["tools"] == [n for n in every_call if n not in unlisted]
    r = await client.patch(
        f"/agents/{r.json()['id']}",
        json={"tools": ["send_sms", "wait_for_other_party"]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["tools"] == ["send_sms"]


async def test_leave_voicemail_is_on_by_default_and_can_be_turned_off(
    client: httpx.AsyncClient, org
) -> None:
    """A switch on the agent, never something the instructions decide."""
    _org_id, headers = org
    created = await _create_agent(client, headers)
    assert created["leave_voicemail"] is True
    r = await client.patch(
        f"/agents/{created['id']}", json={"leave_voicemail": False}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["leave_voicemail"] is False
    # A null leaves it alone: the column is not nullable.
    r = await client.patch(
        f"/agents/{created['id']}", json={"leave_voicemail": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["leave_voicemail"] is False
    got = (await client.get(f"/agents/{created['id']}", headers=headers)).json()
    assert got["leave_voicemail"] is False
    off = await client.post(
        "/agents",
        json={"name": "Quiet", "system_prompt": "Call back.", "leave_voicemail": False},
        headers=headers,
    )
    assert off.status_code == 201, off.text
    assert off.json()["leave_voicemail"] is False


async def test_patch_null_voice_config_is_ignored(
    client: httpx.AsyncClient, org
) -> None:
    """voice_config is not nullable: a null leaves it alone, never stores JSON
    null (which would break every read of the agent and every inbound call)."""
    _org_id, headers = org
    created = await _create_agent(client, headers)
    r = await client.patch(
        f"/agents/{created['id']}",
        json={"voice_config": None, "status": "paused"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_config"] == created["voice_config"]
    assert r.json()["status"] == "paused"
    listed = await client.get("/agents", headers=headers)
    assert listed.status_code == 200


async def test_patch_new_voice_does_not_keep_the_old_provider(
    client: httpx.AsyncClient, org
) -> None:
    """A client that edits the saved voice_config sends the old provider back
    with a new voice; the API finds the new voice's provider instead."""
    _org_id, headers = org
    created = await _create_agent(client, headers)
    r = await client.patch(
        f"/agents/{created['id']}",
        json={"voice_config": {"voice_id": "ara"}},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_config"]["voice_provider"] == "xai"
    edited = {**r.json()["voice_config"], "voice_id": "voice-no-list-knows"}
    r = await client.patch(
        f"/agents/{created['id']}", json={"voice_config": edited}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_config"]["voice_provider"] is None
    cleared = {**r.json()["voice_config"], "voice_provider": "xai"}
    cleared.pop("voice_id")
    r = await client.patch(
        f"/agents/{created['id']}", json={"voice_config": cleared}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_config"]["voice_provider"] is None


async def test_a_voice_outside_hails_voices_needs_the_workspaces_own_key(
    client: httpx.AsyncClient, org, monkeypatch: pytest.MonkeyPatch
) -> None:
    _org_id, headers = org
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    picker = {"voices": [{"provider": "cartesia", "id": "picked"}], "partial": False}
    monkeypatch.setattr(
        voice_catalog, "voice_catalogue", AsyncMock(return_value=picker)
    )
    created = await _create_agent(client, headers)

    r = await client.patch(
        f"/agents/{created['id']}",
        json={"voice_config": {"voice_id": "cloned-voice"}},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert "own key" in r.json()["detail"]
    r = await client.patch(
        f"/agents/{created['id']}",
        json={"voice_config": {"voice_id": "picked"}},
        headers=headers,
    )
    assert r.status_code == 200, r.text


async def test_a_voice_is_checked_in_the_language_the_agent_speaks(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent with no language speaks the workspace's: Hail's voices for
    that language are its voices, with no key of the workspace's own."""
    org_id, headers = org
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")

    async def catalogue(language: str, **_: object) -> dict:
        voices = [{"provider": "cartesia", "id": f"{language}-voice"}]
        return {"voices": voices, "partial": False}

    monkeypatch.setattr(voice_catalog, "voice_catalogue", catalogue)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="gemini",
            params={"language": "fr"},
            is_active=True,
        )
    )
    await async_session.commit()
    created = await _create_agent(client, headers)

    for voice_config, status in (
        ({"voice_id": "en-voice"}, 422),
        ({"voice_id": "fr-voice"}, 200),
        ({"voice_id": "en-voice", "language": "en"}, 200),
    ):
        r = await client.patch(
            f"/agents/{created['id']}",
            json={"voice_config": voice_config},
            headers=headers,
        )
        assert r.status_code == status, r.text


async def test_release_works_without_livekit_settings(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
    voice_provider_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server with no LiveKit settings still releases numbers: LiveKit is
    only touched for a number that was registered for inbound calls."""
    _remove_livekit_settings(monkeypatch)

    org_id, headers = org
    number = await _seed_number(async_session, org_id)
    r = await client.delete(f"/numbers/{number.id}", headers=headers)
    assert r.status_code == 204, r.text
    voice_provider_mock.release_number.assert_awaited_once_with("PN_test")


async def test_text_routing_and_agent_delete_work_without_livekit_settings(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server with no LiveKit settings still routes texts and deletes an
    agent: LiveKit is only touched to change call routing."""
    _remove_livekit_settings(monkeypatch)

    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    number_id = number.id
    r = await client.patch(
        f"/numbers/{number_id}", json={"sms_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["sms_agent_id"] == agent["id"]
    # Clearing the call agent off a number that is not registered is a no-op.
    r = await client.patch(
        f"/numbers/{number_id}", json={"voice_agent_id": None}, headers=headers
    )
    assert r.status_code == 200, r.text

    r = await client.delete(f"/agents/{agent['id']}", headers=headers)
    assert r.status_code == 204, r.text
    async_session.expire_all()
    row = await async_session.get(PhoneNumber, number_id)
    assert row.sms_agent_id is None


async def test_call_routing_without_livekit_settings_is_503(
    client: httpx.AsyncClient,
    org,
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _remove_livekit_settings(monkeypatch)

    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == NOT_CONFIGURED


async def test_routing_503_does_not_name_the_carrier_or_an_env_var(
    client: httpx.AsyncClient, org, async_session: AsyncSession, monkeypatch
) -> None:
    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "")
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "")
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 503
    detail = r.json()["detail"].lower()
    assert "twilio" not in detail
    assert "livekit_" not in detail


async def test_assigning_texts_agent_sets_sms_up(
    client, org, async_session, inbound_hooks, sms_mock
) -> None:
    """A number bought before automatic setup (no messaging service yet) is
    set up the moment a texts agent is assigned; a second assignment does
    not touch the carrier again."""
    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    assert number.messaging_service_sid is None

    r = await client.patch(
        f"/numbers/{number.id}", json={"sms_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert "messaging_service_sid" not in r.json()
    assert (
        await _stored_messaging_sid(async_session, r.json()["id"]) == "MG_test_service"
    )
    sms_mock.attach_number.assert_awaited_once_with(
        messaging_service_sid="MG_test_service", provider_resource_id="PN_test"
    )

    r = await client.patch(
        f"/numbers/{number.id}", json={"sms_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert sms_mock.attach_number.await_count == 1

    # The repair call sets the service's own settings (inbound webhook)
    # again, so a service made before that setting existed still delivers.
    r = await client.post(f"/numbers/{number.id}/enable-sms", headers=headers)
    assert r.status_code == 200, r.text
    assert sms_mock.ensure_messaging_service.await_count == 2
    assert (
        sms_mock.ensure_messaging_service.await_args.kwargs["existing_sid"]
        == "MG_test_service"
    )
    assert sms_mock.attach_number.await_count == 1


async def test_texts_agent_is_not_assigned_when_sms_setup_fails(
    client, org, async_session, inbound_hooks, sms_mock
) -> None:
    from hailhq.core.providers.sms.base import SmsProvisioningError

    org_id, headers = org
    agent = await _create_agent(client, headers)
    number = await _seed_number(async_session, org_id)
    sms_mock.attach_number.side_effect = SmsProvisioningError("carrier said no")

    r = await client.patch(
        f"/numbers/{number.id}", json={"sms_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 502, r.text
    assert "carrier said no" not in r.text
    await async_session.refresh(number)
    assert number.sms_agent_id is None
    assert number.messaging_service_sid is None


async def test_routing_turns_the_channel_on_for_the_agent(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    r = await client.post(
        "/agents",
        json={
            "name": "Email only",
            "system_prompt": "x",
            "voice_enabled": False,
            "sms_enabled": False,
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    agent = r.json()
    assert agent["voice_enabled"] is False
    number = await _seed_number(async_session, org_id)
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_agent_id"] == agent["id"]
    assert r.json()["voice_agent_paused"] is False

    async def channels() -> tuple[bool, bool]:
        body = (await client.get(f"/agents/{agent['id']}", headers=headers)).json()
        return body["voice_enabled"], body["sms_enabled"]

    # Only the channel that was connected.
    assert await channels() == (True, False)
    r = await client.patch(
        f"/numbers/{number.id}", json={"sms_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert await channels() == (True, True)
    rows = (
        await async_session.execute(
            select(AuditLog.payload)
            .where(
                AuditLog.organization_id == org_id,
                AuditLog.action == "agent.update",
                AuditLog.resource_id == uuid.UUID(agent["id"]),
            )
            .order_by(AuditLog.occurred_at)
        )
    ).scalars()
    assert list(rows) == [{"fields": ["voice_enabled"]}, {"fields": ["sms_enabled"]}]

    # An explicit off is kept, and choosing the agent again turns it back on.
    r = await client.patch(
        f"/agents/{agent['id']}", json={"voice_enabled": False}, headers=headers
    )
    assert r.status_code == 200, r.text
    r = await client.patch(
        f"/numbers/{number.id}", json={"sms_agent_id": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert await channels() == (False, True)
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert await channels() == (True, True)


async def test_routing_keeps_a_paused_agent_paused_and_says_so(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    r = await client.post(
        "/agents",
        json={
            "name": "Paused",
            "system_prompt": "x",
            "voice_enabled": False,
            "status": "paused",
        },
        headers=headers,
    )
    agent = r.json()
    number = await _seed_number(async_session, org_id)
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert (r.json()["voice_agent_paused"], r.json()["sms_agent_paused"]) == (
        True,
        False,
    )
    saved = (await client.get(f"/agents/{agent['id']}", headers=headers)).json()
    assert (saved["status"], saved["voice_enabled"]) == ("paused", True)
    listed = (await client.get("/numbers", headers=headers)).json()["items"]
    assert [n["voice_agent_paused"] for n in listed] == [True]
    one = (await client.get(f"/numbers/{number.id}", headers=headers)).json()
    assert one["voice_agent_paused"] is True


async def test_a_failed_connection_leaves_the_agent_channel_off(
    client, org, async_session, inbound_hooks
) -> None:
    org_id, headers = org
    r = await client.post(
        "/agents",
        json={"name": "Email only", "system_prompt": "x", "voice_enabled": False},
        headers=headers,
    )
    agent = r.json()
    number = await _seed_number(async_session, org_id)
    inbound_hooks["attach"].side_effect = RuntimeError("no")
    r = await client.patch(
        f"/numbers/{number.id}", json={"voice_agent_id": agent["id"]}, headers=headers
    )
    assert r.status_code == 502, r.text
    saved = (await client.get(f"/agents/{agent['id']}", headers=headers)).json()
    assert saved["voice_enabled"] is False


async def test_background_sync_finishes_failed_sms_setup_and_refreshes_services(
    org, async_session: AsyncSession, sms_mock
) -> None:
    """Nobody clicks anything: a number whose SMS setup failed is attached by
    the background pass, and an attached number's service is set again once
    per process."""
    from hailhq.api import number_orders

    org_id, _ = org
    number = await _seed_number(async_session, org_id)
    other = PhoneNumber(
        organization_id=org_id,
        e164="+14155550101",
        country_code="US",
        number_type="local",
        capabilities=["voice", "sms"],
        provider="twilio",
        provider_resource_id="PN_other",
        provisioning_state="active",
        messaging_service_sid="MG_old",
    )
    async_session.add(other)
    await async_session.commit()

    number_orders._sms_services_refreshed = False
    await number_orders.sync_sms_setup()

    await async_session.refresh(number)
    assert number.messaging_service_sid == "MG_test_service"
    sms_mock.attach_number.assert_awaited_once()
    refreshed = [
        c.kwargs["existing_sid"]
        for c in sms_mock.ensure_messaging_service.await_args_list
    ]
    assert "MG_old" in refreshed
    assert number_orders._sms_services_refreshed is True

    # Second pass: nothing left to do, no carrier calls.
    calls = sms_mock.ensure_messaging_service.await_count
    await number_orders.sync_sms_setup()
    assert sms_mock.ensure_messaging_service.await_count == calls


async def test_private_prompt_templates_are_not_exposed(client, org) -> None:
    from hailhq.api.main import app
    from hailhq.core import prompts

    _, headers = org
    r = await client.get("/agents/prompt-templates", headers=headers)
    assert r.status_code == 410, r.text
    assert r.json() == {"detail": "Prompt templates are no longer available."}
    for private in (prompts.VOICE_PREAMBLE, prompts.TEXT_PREAMBLE):
        assert private not in r.text
    schema = app.openapi()
    assert "/v1/agents/prompt-templates" not in schema["paths"]
    assert "AgentPromptTemplates" not in schema["components"]["schemas"]


async def _contact(client, headers, name="Sam", phone="+14155550111") -> str:
    r = await client.post(
        "/contacts", json={"name": name, "phone_e164": phone}, headers=headers
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_agent_handover_contacts_round_trip(client, org) -> None:
    _, headers = org
    cid = await _contact(client, headers)
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["handover_contacts"] == [
        {
            "contact_id": cid,
            "name": "Sam",
            "phone_e164": "+14155550111",
            "note": "Billing",
        }
    ]
    agent_id = body["id"]
    r = await client.patch(
        f"/agents/{agent_id}", json={"name": "Desk 2"}, headers=headers
    )
    assert r.json()["handover_contacts"][0]["contact_id"] == cid  # untouched
    r = await client.patch(
        f"/agents/{agent_id}", json={"handover_contacts": []}, headers=headers
    )
    assert r.json()["handover_contacts"] == []
    listed = (await client.get("/agents", headers=headers)).json()["items"]
    assert listed[0]["handover_contacts"] == []


async def test_agent_handover_contact_from_other_org_is_422(client, org) -> None:
    _, headers = org
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": str(uuid.uuid4()), "note": "x"}],
        },
        headers=headers,
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "handover_contacts", 0]


async def test_agent_handover_note_required(client, org) -> None:
    _, headers = org
    cid = await _contact(client, headers)
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": ""}],
        },
        headers=headers,
    )
    assert r.status_code == 422


async def test_agent_handover_blank_note_is_422(client, org) -> None:
    _, headers = org
    cid = await _contact(client, headers)
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": "   "}],
        },
        headers=headers,
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "handover_contacts", 0]


async def test_agent_handover_patch_set_and_null(client, org) -> None:
    _, headers = org
    cid = await _contact(client, headers)
    agent_id = (
        await client.post(
            "/agents", json={"name": "Desk", "system_prompt": "Help."}, headers=headers
        )
    ).json()["id"]
    r = await client.patch(
        f"/agents/{agent_id}",
        json={"handover_contacts": [{"contact_id": cid, "note": " Billing "}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["handover_contacts"][0]["note"] == "Billing"
    r = await client.patch(
        f"/agents/{agent_id}", json={"handover_contacts": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["handover_contacts"]) == 1


async def test_agent_patch_duplicate_name_with_handover_is_409(client, org) -> None:
    _, headers = org
    cid = await _contact(client, headers)
    await client.post(
        "/agents", json={"name": "A", "system_prompt": "Help."}, headers=headers
    )
    b = (
        await client.post(
            "/agents", json={"name": "B", "system_prompt": "Help."}, headers=headers
        )
    ).json()["id"]
    r = await client.patch(
        f"/agents/{b}",
        json={
            "name": "A",
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 409, r.text


async def test_agent_create_with_tools_list_adds_transfer_call(client, org) -> None:
    """An explicit tools list without transfer_call still gets the tool when
    handover contacts are saved (the console's rule)."""
    _, headers = org
    cid = await _contact(client, headers)
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "tools": ["end_call"],
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["tools"] == ["end_call", "transfer_call"]


async def test_agent_create_all_tools_stays_null(client, org) -> None:
    _, headers = org
    cid = await _contact(client, headers)
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["tools"] is None


async def test_agent_create_without_handover_drops_transfer_call(client, org) -> None:
    _, headers = org
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "tools": ["end_call", "transfer_call"],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["tools"] == ["end_call"]


async def test_agent_patch_handover_syncs_transfer_call(client, org) -> None:
    _, headers = org
    cid = await _contact(client, headers)
    agent_id = (
        await client.post(
            "/agents",
            json={"name": "Desk", "system_prompt": "Help.", "tools": ["end_call"]},
            headers=headers,
        )
    ).json()["id"]
    # Set contacts: stored tools list gains transfer_call.
    r = await client.patch(
        f"/agents/{agent_id}",
        json={"handover_contacts": [{"contact_id": cid, "note": "Billing"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["tools"] == ["end_call", "transfer_call"]
    # New tools list without it, contacts stored: it is added back.
    r = await client.patch(
        f"/agents/{agent_id}", json={"tools": ["send_sms"]}, headers=headers
    )
    assert r.json()["tools"] == ["send_sms", "transfer_call"]
    # Clear contacts: the tool goes.
    r = await client.patch(
        f"/agents/{agent_id}", json={"handover_contacts": []}, headers=headers
    )
    assert r.json()["tools"] == ["send_sms"]
    # tools null (all) stays null.
    r = await client.patch(
        f"/agents/{agent_id}",
        json={
            "tools": None,
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.json()["tools"] is None


async def test_agent_patch_does_not_recheck_contacts_already_linked(
    client, org, async_session
) -> None:
    """The console resends the whole list on every save. A linked contact
    whose number is later blocked must not stop an unrelated edit; a newly
    added blocked contact is still refused."""
    from hailhq.core.compliance_gate import add_suppression

    org_id, headers = org
    old = await _contact(client, headers)
    new = await _contact(client, headers, name="Kim", phone="+14155550122")
    agent_id = (
        await client.post(
            "/agents",
            json={
                "name": "Desk",
                "system_prompt": "Help.",
                "handover_contacts": [{"contact_id": old, "note": "Billing"}],
            },
            headers=headers,
        )
    ).json()["id"]
    for phone in ("+14155550111", "+14155550122"):
        await add_suppression(
            async_session,
            organization_id=org_id,
            recipient=phone,
            channel="voice",
            reason="manual",
            source="test",
        )
    await async_session.commit()
    r = await client.patch(
        f"/agents/{agent_id}",
        json={
            "name": "Desk 2",
            "handover_contacts": [{"contact_id": old, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    r = await client.patch(
        f"/agents/{agent_id}",
        json={
            "handover_contacts": [
                {"contact_id": old, "note": "Billing"},
                {"contact_id": new, "note": "Sales"},
            ]
        },
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "handover_contacts", 1]


async def test_agent_handover_max_duration_round_trip(client, org) -> None:
    _, headers = org
    r = await client.post(
        "/agents", json={"name": "Desk", "system_prompt": "Help."}, headers=headers
    )
    assert r.json()["handover_max_duration_seconds"] is None
    agent_id = r.json()["id"]
    r = await client.patch(
        f"/agents/{agent_id}",
        json={"handover_max_duration_seconds": 900},
        headers=headers,
    )
    assert r.json()["handover_max_duration_seconds"] == 900
    r = await client.patch(f"/agents/{agent_id}", json={"name": "D2"}, headers=headers)
    assert r.json()["handover_max_duration_seconds"] == 900  # untouched
    r = await client.patch(
        f"/agents/{agent_id}",
        json={"handover_max_duration_seconds": None},
        headers=headers,
    )
    assert r.json()["handover_max_duration_seconds"] is None
    r = await client.patch(
        f"/agents/{agent_id}",
        json={"handover_max_duration_seconds": 30},
        headers=headers,
    )
    assert r.status_code == 422


async def _team_member(s, org_id, name="Ana", phone="+14155550140") -> str:
    from datetime import datetime, timezone

    from hailhq.core.models import OrganizationMember, User

    user = User(
        id=uuid.uuid4(),
        name=name,
        email=f"{uuid.uuid4().hex}@example.com",
        phone_number=phone,
        created_at=datetime.now(timezone.utc),
    )
    s.add(user)
    s.add(
        OrganizationMember(
            id=uuid.uuid4(),
            user_id=user.id,
            organization_id=org_id,
            role="member",
            created_at=datetime.now(timezone.utc),
        )
    )
    await s.commit()
    return f"member:{user.id}"


async def test_agent_handover_team_member_round_trip(
    client, org, async_session
) -> None:
    org_id, headers = org
    cid = await _contact(client, headers)
    mid = await _team_member(async_session, org_id)
    # The ids GET /contacts returns are the ids handover_contacts takes.
    listed = (await client.get("/contacts", headers=headers)).json()["items"]
    assert {c["id"] for c in listed} >= {cid, mid}
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [
                {
                    "contact_id": mid.upper().replace("MEMBER:", "member:"),
                    "note": "Sales",
                },
                {"contact_id": cid, "note": "Billing"},
            ],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["handover_contacts"] == [
        {
            "contact_id": mid,
            "name": "Ana",
            "phone_e164": "+14155550140",
            "note": "Sales",
        },
        {
            "contact_id": cid,
            "name": "Sam",
            "phone_e164": "+14155550111",
            "note": "Billing",
        },
    ]
    agent_id = r.json()["id"]
    # Resending the same list (as the console does) keeps both.
    r = await client.patch(
        f"/agents/{agent_id}",
        json={
            "handover_contacts": [
                {"contact_id": cid, "note": "Billing"},
                {"contact_id": mid, "note": "Sales"},
            ]
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert [c["contact_id"] for c in r.json()["handover_contacts"]] == [cid, mid]


@pytest.mark.parametrize(
    "case", ["other_org", "no_phone", "duplicate", "malformed", "unknown"]
)
async def test_agent_handover_team_member_rejected(
    client, org, async_session, case
) -> None:
    org_id, headers = org
    mid = await _team_member(async_session, org_id)
    ids = {
        "other_org": [await _team_member(async_session, uuid.uuid4(), "Zed")],
        "no_phone": [await _team_member(async_session, org_id, "Nophone", None)],
        "duplicate": [mid, mid],
        "malformed": ["member:nope"],
        "unknown": [f"member:{uuid.uuid4()}"],
    }[case]
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": i, "note": "x"} for i in ids],
        },
        headers=headers,
    )
    assert r.status_code == 422, r.text


async def _verify_phone(s: AsyncSession, org_id, phone: str) -> None:
    s.add(
        PhoneCheck(
            organization_id=org_id,
            phone_e164=phone,
            method="sms",
            verified_at=datetime.now(timezone.utc),
        )
    )
    await s.commit()


@pytest.fixture()
def handover_check_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handover, "HANDOVER_PHONE_CHECK_ENABLED", True)


async def test_handover_check_is_off_by_default(client, org) -> None:
    """Owner decision: built but off until the console has a code step."""
    _, headers = org
    assert handover.HANDOVER_PHONE_CHECK_ENABLED is False
    cid = await _contact(client, headers)
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text


async def test_handover_new_contact_needs_a_confirmed_phone(
    client, org, async_session, handover_check_on
) -> None:
    org_id, headers = org
    checked = await _contact(client, headers)
    await _verify_phone(async_session, org_id, "+14155550111")
    unchecked = await _contact(client, headers, name="Kim", phone="+14155550122")
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [
                {"contact_id": checked, "note": "Billing"},
                {"contact_id": unchecked, "note": "Sales"},
            ],
        },
        headers=headers,
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"][0]
    assert detail["loc"] == ["body", "handover_contacts", 1]
    assert detail["msg"] == UNCHECKED_PHONE


async def test_handover_member_needs_a_confirmed_phone(
    client, org, async_session, handover_check_on
) -> None:
    org_id, headers = org
    mid = await _team_member(async_session, org_id)
    body = {
        "name": "Desk",
        "system_prompt": "Help.",
        "handover_contacts": [{"contact_id": mid, "note": "Sales"}],
    }
    r = await client.post("/agents", json=body, headers=headers)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "handover_contacts", 0]
    await _verify_phone(async_session, org_id, "+14155550140")
    r = await client.post("/agents", json=body, headers=headers)
    assert r.status_code == 201, r.text


async def test_handover_stopped_check_is_refused(
    client, org, async_session, handover_check_on
) -> None:
    org_id, headers = org
    cid = await _contact(client, headers)
    now = datetime.now(timezone.utc)
    async_session.add(
        PhoneCheck(
            organization_id=org_id,
            phone_e164="+14155550111",
            method="sms",
            verified_at=now,
            stopped_at=now,
        )
    )
    await async_session.commit()
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 422, r.text


async def test_handover_confirmed_phone_saves(
    client, org, async_session, handover_check_on
) -> None:
    org_id, headers = org
    cid = await _contact(client, headers)
    await _verify_phone(async_session, org_id, "+14155550111")
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text


async def test_handover_existing_contact_without_check_is_kept(
    client, org, async_session, monkeypatch
) -> None:
    """A contact linked before the rule (no check) stays when the agent
    is edited; only a newly added one needs a check."""
    org_id, headers = org
    old = await _contact(client, headers)
    agent_id = (
        await client.post(
            "/agents",
            json={
                "name": "Desk",
                "system_prompt": "Help.",
                "handover_contacts": [{"contact_id": old, "note": "Billing"}],
            },
            headers=headers,
        )
    ).json()["id"]
    monkeypatch.setattr(handover, "HANDOVER_PHONE_CHECK_ENABLED", True)
    r = await client.patch(
        f"/agents/{agent_id}",
        json={
            "name": "Desk 2",
            "handover_contacts": [{"contact_id": old, "note": "Billing"}],
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    new = await _contact(client, headers, name="Kim", phone="+14155550122")
    both = [
        {"contact_id": old, "note": "Billing"},
        {"contact_id": new, "note": "Sales"},
    ]
    r = await client.patch(
        f"/agents/{agent_id}", json={"handover_contacts": both}, headers=headers
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "handover_contacts", 1]
    await _verify_phone(async_session, org_id, "+14155550122")
    r = await client.patch(
        f"/agents/{agent_id}", json={"handover_contacts": both}, headers=headers
    )
    assert r.status_code == 200, r.text


async def test_handover_extension_only_contact_needs_no_check(
    client, org, handover_check_on
) -> None:
    _, headers = org
    r = await client.post(
        "/contacts", json={"name": "Desk line", "extension": "204"}, headers=headers
    )
    assert r.status_code == 201, r.text
    r = await client.post(
        "/agents",
        json={
            "name": "Desk",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": r.json()["id"], "note": "Front"}],
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text


async def test_email_enabled_defaults_on_and_can_be_changed(client, org) -> None:
    _, headers = org
    r = await client.post(
        "/agents", json={"name": "Inbox", "system_prompt": "Help."}, headers=headers
    )
    assert r.status_code == 201, r.text
    assert r.json()["email_enabled"] is True
    agent_id = r.json()["id"]
    r = await client.patch(
        f"/agents/{agent_id}", json={"email_enabled": False}, headers=headers
    )
    assert r.json()["email_enabled"] is False
    # Null means leave it: the column is not nullable.
    r = await client.patch(
        f"/agents/{agent_id}", json={"email_enabled": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["email_enabled"] is False
