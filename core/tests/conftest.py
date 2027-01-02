"""Pytest fixtures for core."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from hailhq.core import carrier_places, compliance_gate, voice_catalog
from hailhq.core.config import settings
from hailhq.core.knowledge import tagger
from hailhq.core.providers.voice import twilio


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
def no_kept_twilio_prices(monkeypatch: pytest.MonkeyPatch):
    """Each test starts with no Twilio price kept from another test."""
    monkeypatch.setattr(twilio, "_priced", {})
    monkeypatch.setattr(twilio, "_priced_locks", {})


@pytest.fixture(autouse=True)
def no_live_carrier_place_names(monkeypatch: pytest.MonkeyPatch):
    """Tests never read a carrier's real place names; none unless a test
    sets them."""
    monkeypatch.setattr(carrier_places, "other_names", AsyncMock(return_value=[]))


@pytest.fixture(autouse=True)
def no_live_intent_model(monkeypatch: pytest.MonkeyPatch):
    """Tests never call a real model for the send intent check: it is not
    configured, unless a test sets it."""
    monkeypatch.setattr(compliance_gate, "text_reader_configured", lambda: False)


@pytest.fixture(autouse=True)
def no_live_tag_model(monkeypatch: pytest.MonkeyPatch):
    """Tests never call a real model for automatic tags: no answer, unless a
    test sets one."""
    monkeypatch.setattr(tagger, "read_text", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def no_live_reranker(monkeypatch: pytest.MonkeyPatch):
    """Tests never call the real re-ranker: no key, unless a test sets one
    (a COHERE_API_KEY in the .env would otherwise send billed requests)."""
    monkeypatch.setattr(settings, "cohere_api_key", "")
