from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.api.routes.internal.call_settings import get_call_settings
from hailhq.core.config import settings
from hailhq.core.disclosure import (
    AFTER_GREETING_LINE,
    BUILT_IN_LINES,
    DEFAULT_INBOUND_LINE,
    DEFAULT_OUTBOUND_LINE,
)
from hailhq.core.models import OrganizationCallSettings


@pytest.mark.asyncio
async def test_reads_current_service_default(monkeypatch):
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 420)
    db = AsyncMock()
    db.get.return_value = None
    org = uuid4()
    result = await get_call_settings(org, db)
    assert result["max_duration_seconds"] == 420
    assert result["default_max_duration_seconds"] == 420
    assert result["uses_default"] is True
    assert result["recording_retention_days"] == settings.hail_recording_retention_days
    # No server default: transcripts are kept unless the workspace chose.
    assert result["transcript_enabled"] is True
    assert result["transcript_retention_days"] is None
    assert result["ai_disclosure_line"] is None
    assert result["recording_confirmed"] is False
    assert result["recording_enabled"] is True
    # Calls without an agent stay in their language until someone turns
    # following on.
    assert result["follow_caller_language"] is False
    assert result["default_ai_disclosure_lines"] == {
        "outbound": DEFAULT_OUTBOUND_LINE,
        "inbound": DEFAULT_INBOUND_LINE,
        "after_greeting": AFTER_GREETING_LINE,
    }
    db.get.assert_awaited_once_with(OrganizationCallSettings, org)


@pytest.mark.asyncio
async def test_lists_the_built_in_lines_in_every_language():
    db = AsyncMock()
    db.get.return_value = None
    lines = (await get_call_settings(uuid4(), db))["built_in_ai_lines"]
    assert set(lines) == set(BUILT_IN_LINES)
    assert lines["en"] == {
        "outbound": DEFAULT_OUTBOUND_LINE,
        "inbound": DEFAULT_INBOUND_LINE,
        "after_greeting": AFTER_GREETING_LINE,
    }
    for code, said in lines.items():
        assert said["inbound"] == BUILT_IN_LINES[code].inbound
        assert said["outbound"] == BUILT_IN_LINES[code].outbound
        assert said["after_greeting"] == BUILT_IN_LINES[code].after_greeting


@pytest.mark.asyncio
async def test_workspace_override_wins(monkeypatch):
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 420)
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        recording_enabled=None,
        recording_retention_days=None,
        transcript_enabled=True,
        transcript_retention_days=None,
        recording_confirmed_at=None,
        max_duration_seconds=120,
        ai_disclosure_line="AI for {org}.",
        follow_caller_language=True,
    )
    result = await get_call_settings(uuid4(), db)
    assert result["max_duration_seconds"] == 120
    assert result["uses_default"] is False
    assert result["ai_disclosure_line"] == "AI for {org}."
    assert result["follow_caller_language"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   ", "\u0085", "\u00a0\t"])
async def test_a_blank_workspace_line_reads_as_not_set(blank):
    """The console shows what a call says: a line of only spaces is no
    workspace line, so calls use the built-in one."""
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        follow_caller_language=False,
        recording_enabled=None,
        recording_retention_days=None,
        transcript_enabled=True,
        transcript_retention_days=None,
        recording_confirmed_at=None,
        max_duration_seconds=None,
        ai_disclosure_line=blank,
    )
    result = await get_call_settings(uuid4(), db)
    assert result["ai_disclosure_line"] is None


@pytest.mark.asyncio
async def test_line_only_row_keeps_default_duration(monkeypatch):
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 420)
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        follow_caller_language=False,
        recording_enabled=None,
        recording_retention_days=None,
        transcript_enabled=True,
        transcript_retention_days=None,
        recording_confirmed_at=None,
        max_duration_seconds=None,
        ai_disclosure_line="AI for {org}.",
    )
    result = await get_call_settings(uuid4(), db)
    assert result["max_duration_seconds"] == 420
    assert result["uses_default"] is True


@pytest.mark.asyncio
async def test_route_requires_internal_signature(monkeypatch):
    import hashlib
    import hmac

    import httpx
    from fastapi import FastAPI
    from hailhq.api.routes.internal.call_settings import router
    from hailhq.core.db import get_session

    monkeypatch.setattr(settings, "hail_internal_secret", "test-secret")
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 420)
    db = AsyncMock()
    db.get.return_value = None

    async def session():
        yield db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = f"/internal/orgs/{uuid4()}/call-settings"
        assert (await client.get(path)).status_code == 401
        signature = hmac.new(b"test-secret", b"", hashlib.sha256).hexdigest()
        response = await client.get(
            path, headers={"X-Hail-Signature": f"sha256={signature}"}
        )
        assert response.status_code == 200
        assert response.json()["max_duration_seconds"] == 420
    assert not any("call-settings" in path for path in app.openapi()["paths"])


@pytest.mark.parametrize("days", [None, 7, 30, 365])
async def test_workspace_recording_retention_wins(monkeypatch, days):
    """A saved row's period is reported as it is. None is one of them: kept
    while the account is open, never the server's period."""
    monkeypatch.setattr(settings, "hail_recording_retention_days", 365)
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        follow_caller_language=False,
        recording_enabled=True,
        recording_retention_days=days,
        transcript_enabled=True,
        transcript_retention_days=None,
        recording_confirmed_at=None,
        max_duration_seconds=None,
        ai_disclosure_line=None,
    )
    result = await get_call_settings(uuid4(), db)
    assert result["recording_retention_days"] == days


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("days", [None, 7, 30, 365])
async def test_workspace_transcript_retention_is_reported(enabled, days):
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        follow_caller_language=False,
        recording_enabled=True,
        recording_retention_days=None,
        transcript_enabled=enabled,
        transcript_retention_days=days,
        recording_confirmed_at=None,
        max_duration_seconds=None,
        ai_disclosure_line=None,
    )
    result = await get_call_settings(uuid4(), db)
    # The saved days are reported also while the switch is off.
    assert result["transcript_enabled"] is enabled
    assert result["transcript_retention_days"] == days


@pytest.mark.asyncio
async def test_confirmed_recording_choice_is_reported():
    from datetime import datetime, timezone

    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        follow_caller_language=False,
        recording_enabled=True,
        recording_retention_days=30,
        transcript_enabled=True,
        transcript_retention_days=None,
        recording_confirmed_at=datetime.now(timezone.utc),
        max_duration_seconds=None,
        ai_disclosure_line=None,
    )
    result = await get_call_settings(uuid4(), db)
    assert result["recording_confirmed"] is True
    assert result["recording_retention_days"] == 30
