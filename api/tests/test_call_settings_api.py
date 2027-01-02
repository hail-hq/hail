"""``GET`` and ``PATCH /v1/call-settings``: the workspace call settings the
console saves, through the API with the same checks."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from hailhq.core.config import SELF_HOSTED_ORG_ID, settings
from hailhq.core.models import (
    AuditLog,
    Call,
    OrganizationCallSettings,
    OrganizationMember,
)
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from .test_ai_line_on_save import HIDES_AI, TELLS_AI, model  # noqa: F401

URL = "/v1/call-settings"


@pytest.fixture()
def headers(org_and_key: tuple) -> dict[str, str]:
    return {"Authorization": f"Bearer {org_and_key[2]}"}


async def _row(session: AsyncSession, org_id) -> OrganizationCallSettings | None:
    row = await session.get(OrganizationCallSettings, org_id)
    if row is not None:
        await session.refresh(row)
    return row


async def test_a_new_workspace_reads_the_defaults(
    client: httpx.AsyncClient, headers, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 420)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["follow_caller_language"] is False
    assert body["max_duration_seconds"] is None
    assert body["default_max_duration_seconds"] == 420
    assert body["ai_disclosure_line"] is None
    assert body["recording_retention_days"] == settings.hail_recording_retention_days
    # No choice: transcripts and summaries are kept while the account is open.
    assert body["transcript_enabled"] is True
    assert body["transcript_retention_days"] is None
    assert set(body) == {
        "follow_caller_language",
        "recording_enabled",
        "recording_available",
        "recording_retention_days",
        "transcript_enabled",
        "transcript_retention_days",
        "max_duration_seconds",
        "default_max_duration_seconds",
        "ai_disclosure_line",
    }
    assert (await client.get(URL)).status_code == 401


async def test_patch_changes_only_the_fields_sent(
    client: httpx.AsyncClient, async_session: AsyncSession, org_and_key, headers
) -> None:
    org_id = org_and_key[0]
    r = await client.patch(URL, json={"follow_caller_language": True}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["follow_caller_language"] is True

    r = await client.patch(URL, json={"max_duration_seconds": 900}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["max_duration_seconds"] == 900
    assert r.json()["follow_caller_language"] is True

    r = await client.patch(URL, json={}, headers=headers)
    assert r.json()["max_duration_seconds"] == 900

    # Null returns the limit to the default; the switch stays.
    r = await client.patch(URL, json={"max_duration_seconds": None}, headers=headers)
    assert r.json()["max_duration_seconds"] is None
    assert r.json()["follow_caller_language"] is True
    row = await _row(async_session, org_id)
    assert row.max_duration_seconds is None and row.follow_caller_language is True
    # Recording was never sent: the console still asks for the choice once.
    assert row.recording_confirmed_at is None


@pytest.mark.parametrize(
    "body",
    [
        {"follow_caller_language": None},
        {"recording_enabled": None},
        {"recording_retention_days": 14},
        {"recording_retention_days": 0},
        {"recording_retention_days": True},
        {"transcript_retention_days": 14},
        {"transcript_retention_days": -1},
        # 0 is no period: ``transcript_enabled`` turns transcripts off.
        {"transcript_retention_days": 0},
        {"transcript_enabled": None},
        {"transcript_enabled": "sometimes"},
        # A true or false is never read as a number of days.
        {"transcript_retention_days": False},
        {"transcript_retention_days": True},
        {"max_duration_seconds": 30},
        {"max_duration_seconds": 3601},
        {"follow_caller_language": "sometimes"},
        # A misspelled field is refused, never a 200 that changes nothing.
        {"follow_caller_languages": True},
    ],
)
async def test_bad_values_are_refused(client: httpx.AsyncClient, headers, body) -> None:
    r = await client.patch(URL, json=body, headers=headers)
    assert r.status_code == 422, r.text


async def test_the_transcript_switch_is_saved_and_keeps_the_days(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
) -> None:
    r = await client.patch(
        URL,
        json={"transcript_enabled": False, "transcript_retention_days": 30},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["transcript_enabled"] is False
    assert r.json()["transcript_retention_days"] == 30
    saved = select(
        OrganizationCallSettings.transcript_enabled,
        OrganizationCallSettings.transcript_retention_days,
        OrganizationCallSettings.recording_enabled,
    ).where(OrganizationCallSettings.organization_id == org_and_key[0])
    # Recording has its own switch: it was not sent, so it is not saved.
    assert (await async_session.execute(saved)).one() == (False, 30, None)

    r = await client.patch(URL, json={"transcript_enabled": True}, headers=headers)
    assert r.status_code == 200, r.text
    got = (await client.get(URL, headers=headers)).json()
    assert got["transcript_enabled"] is True
    assert got["transcript_retention_days"] == 30
    assert (await async_session.execute(saved)).one() == (True, 30, None)


@pytest.mark.parametrize("days", [7, 30, 365])
async def test_transcript_days_are_saved_and_null_keeps_them_again(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
    days,
) -> None:
    r = await client.patch(
        URL, json={"transcript_retention_days": days}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["transcript_retention_days"] == days
    assert r.json()["transcript_enabled"] is True
    assert (await client.get(URL, headers=headers)).json()[
        "transcript_retention_days"
    ] == days
    # Another setting's change leaves the choice alone.
    r = await client.patch(URL, json={"follow_caller_language": True}, headers=headers)
    assert r.json()["transcript_retention_days"] == days
    saved = select(
        OrganizationCallSettings.transcript_retention_days,
        OrganizationCallSettings.recording_confirmed_at,
    ).where(OrganizationCallSettings.organization_id == org_and_key[0])
    # Recording was never sent: the console still asks for the choice once.
    assert (await async_session.execute(saved)).one() == (days, None)

    r = await client.patch(
        URL, json={"transcript_retention_days": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["transcript_retention_days"] is None
    assert (await async_session.execute(saved)).one() == (None, None)


async def test_recording_saves_the_choice(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    r = await client.patch(
        URL,
        json={"recording_enabled": False, "recording_retention_days": 7},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["recording_enabled"] is False
    assert r.json()["recording_retention_days"] == 7
    row = await _row(async_session, org_and_key[0])
    assert row.recording_enabled is False
    assert row.recording_confirmed_at is not None


async def test_recording_on_is_refused_where_the_server_cannot_record(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
    monkeypatch,
    model,  # noqa: F811
) -> None:
    """Refused before anything is saved, the AI line in the same request
    included."""
    monkeypatch.setattr(settings, "hail_recording_enabled", False)
    r = await client.patch(
        URL,
        json={"recording_enabled": True, "ai_disclosure_line": TELLS_AI},
        headers=headers,
    )
    assert r.status_code == 409, r.text
    assert await _row(async_session, org_and_key[0]) is None


async def test_the_ai_line_is_checked_like_the_console(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
    model,  # noqa: F811
) -> None:
    r = await client.patch(
        URL,
        json={"ai_disclosure_line": HIDES_AI, "follow_caller_language": True},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    # A refused line saves nothing else either.
    assert await _row(async_session, org_and_key[0]) is None

    r = await client.patch(
        URL, json={"ai_disclosure_line": f"  {TELLS_AI} "}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["ai_disclosure_line"] == TELLS_AI

    r = await client.patch(URL, json={"ai_disclosure_line": "   "}, headers=headers)
    assert r.json()["ai_disclosure_line"] is None


async def test_only_owners_and_admins_change_settings(
    client: httpx.AsyncClient, async_session: AsyncSession, org_and_key, headers
) -> None:
    org_id = org_and_key[0]
    await async_session.execute(
        update(OrganizationMember)
        .where(OrganizationMember.organization_id == org_id)
        .values(role="member")
    )
    await async_session.commit()
    r = await client.patch(URL, json={"follow_caller_language": True}, headers=headers)
    assert r.status_code == 403, r.text
    assert (await client.get(URL, headers=headers)).status_code == 200
    await async_session.execute(
        update(OrganizationMember)
        .where(OrganizationMember.organization_id == org_id)
        .values(role="admin")
    )
    await async_session.commit()
    r = await client.patch(URL, json={"follow_caller_language": True}, headers=headers)
    assert r.status_code == 200, r.text


async def test_a_call_without_an_agent_follows_the_saved_switch(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    await add_phone_number(async_session, org_and_key[0])
    r = await client.patch(URL, json={"follow_caller_language": True}, headers=headers)
    assert r.status_code == 200, r.text
    r = await client.post(
        "/v1/calls",
        json={"to": "+14155559999", "system_prompt": "Hi.", "recipient_consent": True},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert md["follow_caller_language"] is True


async def test_the_first_change_keeps_every_other_setting(
    client: httpx.AsyncClient, headers, monkeypatch
) -> None:
    """The first PATCH creates the saved row; the settings not sent still
    read as before."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    before = (await client.get(URL, headers=headers)).json()
    r = await client.patch(URL, json={"follow_caller_language": True}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json() == {**before, "follow_caller_language": True}


async def test_recording_turns_on_where_the_server_records(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    await client.patch(URL, json={"recording_enabled": False}, headers=headers)
    r = await client.patch(URL, json={"recording_enabled": True}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["recording_enabled"] is True
    row = await _row(async_session, org_and_key[0])
    assert row.recording_enabled is True and row.recording_confirmed_at is not None


async def test_a_change_is_in_the_audit_log(
    client: httpx.AsyncClient, async_session: AsyncSession, org_and_key, headers
) -> None:
    """Which settings changed and by whom; a refused or empty change adds
    nothing."""
    org_id, key, _ = org_and_key
    for body, status in (
        ({}, 200),
        ({"max_duration_seconds": 30}, 422),
        ({"recording_enabled": False, "follow_caller_language": True}, 200),
    ):
        r = await client.patch(URL, json=body, headers=headers)
        assert r.status_code == status, r.text
    rows = (
        await async_session.scalars(
            select(AuditLog).where(
                AuditLog.organization_id == org_id,
                AuditLog.action == "call_settings.update",
            )
        )
    ).all()
    assert [row.payload for row in rows] == [
        {"fields": ["follow_caller_language", "recording_enabled"]}
    ]
    assert rows[0].api_key_id == key.id and rows[0].actor_kind == "api_key"


@pytest.mark.parametrize("saved", [None, False, True])
async def test_the_shared_key_recording_choice_reaches_the_next_call(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch,
    saved: bool | None,
) -> None:
    """A self-hosted server records unless its operator saved it off."""
    monkeypatch.setattr(settings, "hail_api_key", "shared-test-key")
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    shared = {"Authorization": "Bearer shared-test-key"}
    await add_phone_number(async_session, SELF_HOSTED_ORG_ID)
    if saved is not None:
        r = await client.patch(URL, json={"recording_enabled": saved}, headers=shared)
        assert r.status_code == 200, r.text
    r = await client.post(
        "/v1/calls",
        json={"to": "+14155559999", "system_prompt": "Hi.", "recipient_consent": True},
        headers=shared,
    )
    assert r.status_code == 201, r.text
    call = await async_session.get(Call, UUID(r.json()["id"]))
    assert call.metadata_["recording_enabled"] is (saved is not False)


async def test_recording_days_null_keeps_recordings_while_the_account_is_open(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
) -> None:
    saved = select(OrganizationCallSettings.recording_retention_days).where(
        OrganizationCallSettings.organization_id == org_and_key[0]
    )
    r = await client.patch(
        URL, json={"recording_retention_days": None}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["recording_retention_days"] is None
    assert (await client.get(URL, headers=headers)).json()[
        "recording_retention_days"
    ] is None
    assert (await async_session.execute(saved)).scalar_one() is None
    # Another setting's change leaves the choice alone.
    r = await client.patch(URL, json={"transcript_enabled": False}, headers=headers)
    assert r.json()["recording_retention_days"] is None

    r = await client.patch(URL, json={"recording_retention_days": 365}, headers=headers)
    assert r.json()["recording_retention_days"] == 365
    assert (await async_session.execute(saved)).scalar_one() == 365


@pytest.mark.parametrize("server_days", [7, 30])
async def test_a_first_save_of_another_setting_starts_the_row_with_a_period(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key,
    headers,
    monkeypatch,
    server_days,
) -> None:
    """A workspace's first settings row never holds NULL for the recording
    period by accident: NULL keeps recordings while the account is open."""
    monkeypatch.setattr(settings, "hail_recording_retention_days", server_days)
    r = await client.patch(URL, json={"transcript_enabled": False}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["recording_retention_days"] == server_days
    saved = select(OrganizationCallSettings.recording_retention_days).where(
        OrganizationCallSettings.organization_id == org_and_key[0]
    )
    assert (await async_session.execute(saved)).scalar_one() == server_days


async def test_a_row_saved_by_sql_without_the_period_holds_30_days(
    async_session: AsyncSession,
) -> None:
    """The console saves one setting at a time by SQL: the column's default
    gives such a row 30 days."""
    org = uuid4()
    await async_session.execute(
        text(
            "INSERT INTO organization_call_settings "
            "(organization_id, transcript_enabled, transcript_retention_days) "
            "VALUES (:org, false, NULL)"
        ),
        {"org": org},
    )
    await async_session.commit()
    row = await async_session.get(OrganizationCallSettings, org)
    assert row.recording_retention_days == 30
