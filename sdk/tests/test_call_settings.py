"""``client.call_settings``: the workspace call settings, request shapes."""

from __future__ import annotations

import json

import httpx
import respx
from hail import CallSettings, Client


def make_call_settings(**overrides) -> dict:
    """Server-shaped JSON for GET and PATCH /call-settings."""
    return {
        "follow_caller_language": False,
        "recording_enabled": True,
        "recording_available": True,
        "recording_retention_days": 30,
        "transcript_enabled": True,
        "transcript_retention_days": None,
        "max_duration_seconds": None,
        "default_max_duration_seconds": 300,
        "ai_disclosure_line": None,
        **overrides,
    }


@respx.mock
async def test_get(base_url: str, api_key: str) -> None:
    respx.get(f"{base_url}/call-settings").mock(
        return_value=httpx.Response(200, json=make_call_settings())
    )
    async with Client(api_key=api_key, base_url=base_url) as client:
        got = await client.call_settings.get()
    assert isinstance(got, CallSettings)
    assert got.follow_caller_language is False
    assert got.max_duration_seconds is None


@respx.mock
async def test_update_sends_only_the_fields_given(base_url: str, api_key: str) -> None:
    route = respx.patch(f"{base_url}/call-settings").mock(
        return_value=httpx.Response(
            200, json=make_call_settings(follow_caller_language=True)
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as client:
        got = await client.call_settings.update(follow_caller_language=True)
        assert got.follow_caller_language is True
        await client.call_settings.update(max_duration_seconds=None)
        await client.call_settings.update(transcript_enabled=False)
        await client.call_settings.update(transcript_retention_days=30)
        await client.call_settings.update(transcript_retention_days=None)
    bodies = [json.loads(call.request.content) for call in route.calls]
    assert bodies == [
        {"follow_caller_language": True},
        {"max_duration_seconds": None},
        {"transcript_enabled": False},
        {"transcript_retention_days": 30},
        {"transcript_retention_days": None},
    ]


def test_transcripts_are_kept_when_the_server_names_no_switch() -> None:
    """An answer without ``transcript_enabled`` reads as the default, kept."""
    answer = make_call_settings()
    del answer["transcript_enabled"]
    assert CallSettings.model_validate(answer).transcript_enabled is True
    off = CallSettings.model_validate(make_call_settings(transcript_enabled=False))
    assert off.transcript_enabled is False


def test_recordings_kept_while_the_account_is_open_parse() -> None:
    kept = CallSettings.model_validate(
        make_call_settings(recording_retention_days=None)
    )
    assert kept.recording_retention_days is None
