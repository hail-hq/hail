"""Pytest fixtures for the voicebot service."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from hailhq.core import voice_catalog
from hailhq.core.config import settings
from hailhq.core.testing.fixtures import (  # noqa: F401
    async_session,
    database_schemas,
    database_url,
    db,
    fresh_db_pools,
    session_factory,
)
from hailhq.voicebot import ring_room

from ._fakes import FAKE_ROOMS, fake_room


@pytest.fixture(autouse=True)
def fake_ring_rooms(monkeypatch: pytest.MonkeyPatch):
    """Ring rooms are fake rooms found by name (tests/_fakes.FAKE_ROOMS)."""
    FAKE_ROOMS.clear()
    monkeypatch.setattr(ring_room, "_new_room", fake_room)
    monkeypatch.setattr(ring_room, "_token", lambda _room, _identity: "token")
    yield
    FAKE_ROOMS.clear()


@pytest.fixture(autouse=True)
def no_live_voice_lists(monkeypatch: pytest.MonkeyPatch):
    """Tests never load a provider's real voice list; each starts empty."""
    voice_catalog.reset_preset_voice_cache()
    monkeypatch.setattr(
        voice_catalog, "_fetch_preset_voices", AsyncMock(return_value=[])
    )
    yield
    voice_catalog.reset_preset_voice_cache()


@pytest.fixture(autouse=True)
def no_live_reranker(monkeypatch: pytest.MonkeyPatch):
    """Tests never call the real re-ranker: no key, unless a test sets one
    (a COHERE_API_KEY in the .env would otherwise send billed requests)."""
    monkeypatch.setattr(settings, "cohere_api_key", "")
