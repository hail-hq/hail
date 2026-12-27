"""BYO resolution: precedence, fail-fast, fallback wrapping, key decryption."""

from __future__ import annotations

import inspect
import uuid
from dataclasses import dataclass
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import ANY, Mock

import pytest
from hailhq.core import approved_voices
from hailhq.core.approved_voices import ApprovedVoice
from hailhq.core.config import settings
from hailhq.core.models import OrgProviderConfig
from hailhq.core.secret_cipher import generate_key
from hailhq.core.voice_catalog import (
    default_voice_owner,
    playback_voices,
    preset_voice_owner,
)
from hailhq.voicebot import pipeline
from hailhq.voicebot.pipeline import (
    ProviderKeyError,
    ResolvedLayer,
    build_llm,
    build_stt,
    build_tts,
    call_voice_gender,
    decrypt_llm_metadata,
    inherited_voice_gender,
    resolve_org_configs,
)
from hailhq.voicebot.spell import WithoutSpellTags


@pytest.fixture(autouse=True)
def house_keys(monkeypatch):
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    monkeypatch.setattr(settings, "cartesia_voice_id", "house-voice")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    monkeypatch.setattr(settings, "google_cloud_project", "")
    monkeypatch.setattr(settings, "xai_api_key", "")
    monkeypatch.setattr(settings, "assemblyai_api_key", "")
    monkeypatch.setattr(settings, "deepgram_model", "nova-3")
    monkeypatch.setattr(settings, "speechmatics_model", "linden-1")
    monkeypatch.setattr(settings, "openai_model", "gpt-4.1")
    monkeypatch.setattr(settings, "anthropic_model", "claude-sonnet-5-5")
    monkeypatch.setattr(settings, "anthropic_backup_model", "claude-haiku-5-5")


# The provider the call worker's voice-list lookup finds for each preset voice.
_OWNERS = {
    "Charon": "gemini",
    "Kore": "gemini",
    "ara": "xai",
    "aai-audrey": "assemblyai",
}


@dataclass
class Captured:
    kwargs: dict


@pytest.fixture()
def captured_plugins(monkeypatch):
    """Stub every plugin constructor to capture kwargs instead of dialing out.

    The stub also carries the minimal attribute surface the real
    ``livekit.agents.tts.FallbackAdapter``/``stt.FallbackAdapter`` validate at
    construction time (``num_channels``, ``sample_rate``, ``capabilities``,
    ``label``, ``.on()``), ``test_fallback_enabled_wraps_house_after_byo``
    exercises the real (unmocked) ``FallbackAdapter``, which reads these off
    each wrapped instance before ``build_tts``/``build_stt`` ever calls
    ``.synthesize()``/``.recognize()``.
    """
    calls: dict[str, list[Captured]] = {}

    def make(name):
        class Stub:
            num_channels = 1
            sample_rate = 24000

            class capabilities:
                streaming = False
                aligned_transcript = False
                interim_results = False
                diarization = False

            label = name

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                calls.setdefault(name, []).append(Captured(kwargs))

            # No pause mark of its own.
            markup = SimpleNamespace(convert=lambda text: text)

            def on(self, *args, **kwargs):
                pass

        return Stub

    monkeypatch.setattr(pipeline.cartesia_plugin, "TTS", make("cartesia"))
    monkeypatch.setattr(pipeline.elevenlabs_plugin, "TTS", make("elevenlabs"))
    monkeypatch.setattr(pipeline.deepgram_plugin, "STT", make("deepgram"))
    monkeypatch.setattr(pipeline.openai_plugin, "LLM", make("openai"))
    monkeypatch.setattr(pipeline.openai_plugin.responses, "LLM", make("openai"))
    monkeypatch.setattr(pipeline.google_plugin, "LLM", make("google"))
    monkeypatch.setattr(pipeline.google_plugin.beta, "GeminiTTS", make("gemini"))
    monkeypatch.setattr(pipeline, "_AnthropicLLM", make("anthropic"))
    monkeypatch.setattr(pipeline.xai_plugin, "TTS", make("xai"))
    return calls


def test_tts_org_key_and_voice_passed_explicitly(captured_plugins) -> None:
    org = ResolvedLayer(
        provider="cartesia",
        api_key="org-key",
        params={"voice_id": "org-voice", "model": "sonic-3.5"},
        fallback_enabled=False,
    )
    build_tts(org, voice_id_override=None)
    kw = captured_plugins["cartesia"][0].kwargs
    assert kw["api_key"] == "org-key"
    assert kw["voice"] == "org-voice"


def test_per_call_voice_id_beats_org_params(captured_plugins) -> None:
    org = ResolvedLayer(
        provider="cartesia",
        api_key="org-key",
        params={"voice_id": "org-voice"},
        fallback_enabled=False,
    )
    build_tts(org, voice_id_override="per-call-voice")
    assert captured_plugins["cartesia"][0].kwargs["voice"] == "per-call-voice"


def test_house_default_when_no_org_config(captured_plugins) -> None:
    build_tts(None, voice_id_override=None)
    kw = captured_plugins["cartesia"][0].kwargs
    assert "api_key" not in kw  # house path keeps env-driven key sourcing
    assert kw["voice"] == "house-voice"


def test_llm_org_anthropic(captured_plugins) -> None:
    org = ResolvedLayer(
        provider="anthropic",
        api_key="org-anthropic",
        params={"model": "claude-sonnet-4-6"},
        fallback_enabled=False,
    )
    build_llm(None, org)
    kw = captured_plugins["anthropic"][0].kwargs
    assert kw["api_key"] == "org-anthropic"
    assert kw["model"] == "claude-sonnet-4-6"


def test_org_gemini_model_without_its_own_key_runs_on_hails_vertex_project(
    captured_plugins, monkeypatch
) -> None:
    """The plugin would read environment variables Hail does not set, so
    Vertex AI and Hail's project are passed by name."""
    monkeypatch.setattr(settings, "google_cloud_project", "test-project")
    monkeypatch.setattr(settings, "google_cloud_chat_location", "eu")
    org = ResolvedLayer(
        provider="google",
        api_key=None,
        params={"model": "gemini-3-flash"},
        fallback_enabled=False,
    )
    build_llm(None, org)
    kwargs = captured_plugins["google"][0].kwargs
    assert (kwargs["vertexai"], kwargs["project"]) == (True, "test-project")
    # Chat models run in their own location, apart from speech.
    assert kwargs["location"] == "eu"
    assert "api_key" not in kwargs


def test_bad_chat_location_drops_only_the_house_gemini_backup(
    captured_plugins, monkeypatch
) -> None:
    """A chat location Google cannot serve skips Gemini; the other house
    models still answer."""
    monkeypatch.setattr(settings, "google_cloud_project", "test-project")
    monkeypatch.setattr(settings, "google_cloud_chat_location", "europe-west3")
    assert pipeline.house_llm("google", "gemini-3-flash") is None
    assert not captured_plugins.get("google")


def test_bad_chat_location_fails_a_workspace_gemini_cleanly(
    captured_plugins, monkeypatch
) -> None:
    """A workspace Gemini on Hail's project fails like a missing key, which
    texts and email catch, not with a raw ValueError."""
    monkeypatch.setattr(settings, "google_cloud_project", "test-project")
    monkeypatch.setattr(settings, "google_cloud_chat_location", "europe-west3")
    org = ResolvedLayer(
        provider="google",
        api_key=None,
        params={"model": "gemini-3-flash"},
        fallback_enabled=False,
    )
    with pytest.raises(ProviderKeyError, match="house google model unavailable"):
        build_llm(None, org)
    assert not captured_plugins.get("google")


def test_per_call_llm_beats_org_config(captured_plugins) -> None:
    org = ResolvedLayer(
        provider="google",
        api_key="g",
        params={"model": "gemini-3-flash"},
        fallback_enabled=False,
    )
    build_llm(
        {"base_url": "https://api.openai.com/v1", "api_key": "per-call", "model": "m"},
        org,
    )
    assert captured_plugins["openai"][0].kwargs["api_key"] == "per-call"
    assert "google" not in captured_plugins


def test_byo_layer_without_key_or_house_key_fails_fast(
    captured_plugins, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    org = ResolvedLayer(
        provider="elevenlabs", api_key=None, params={}, fallback_enabled=False
    )
    # params-only row on a provider Hail has no house key for -> ProviderKeyError
    with pytest.raises(ProviderKeyError):
        build_tts(org, voice_id_override=None)


def test_build_stt_unknown_org_provider_fails_fast(captured_plugins) -> None:
    """An org stt row on a provider other than deepgram must fail fast, not
    silently bill Hail's house Deepgram key for a BYO org (parity with
    org_llm/_org_tts)."""
    org = ResolvedLayer(
        provider="whisper-cloud", api_key="org-key", params={}, fallback_enabled=False
    )
    with pytest.raises(ProviderKeyError):
        build_stt(org)
    assert "deepgram" not in captured_plugins


def test_stt_org_speechmatics_key_used(captured_plugins) -> None:
    """``_api_key`` verified against the installed
    livekit-plugins-speechmatics==1.6.6 (``speechmatics.STT.__init__`` stores
    the resolved key on ``self._api_key``); revisit if it changes."""
    from hailhq.voicebot.pipeline import ResolvedLayer, build_stt

    org = ResolvedLayer(
        provider="speechmatics",
        api_key="sm-org-key",
        params={},
        fallback_enabled=False,
    )
    stt = build_stt(org=org, language="sv", provider="speechmatics")
    assert stt._api_key == "sm-org-key"


def test_stt_org_speechmatics_operating_point_standard(captured_plugins) -> None:
    from hailhq.voicebot.pipeline import ResolvedLayer, build_stt

    org = ResolvedLayer(
        provider="speechmatics",
        api_key="sm-org-key",
        params={"operating_point": "standard"},
        fallback_enabled=False,
    )
    stt = build_stt(org=org, language="sv", provider="speechmatics")
    assert stt._stt_options.model == "linden-1"


def test_stt_org_speechmatics_operating_point_defaults_enhanced(
    captured_plugins,
) -> None:
    from hailhq.voicebot.pipeline import ResolvedLayer, build_stt

    org = ResolvedLayer(
        provider="speechmatics", api_key="sm-org-key", params={}, fallback_enabled=False
    )
    stt = build_stt(org=org, language="sv", provider="speechmatics")
    assert stt._stt_options.model == "linden-1"


def test_stt_org_row_ignored_when_pinned_to_other_provider(
    captured_plugins,
) -> None:
    from hailhq.voicebot.pipeline import ResolvedLayer, build_stt
    from livekit.plugins import deepgram as deepgram_plugin

    org = ResolvedLayer(
        provider="speechmatics",
        api_key="sm-org-key",
        params={},
        fallback_enabled=False,
    )
    # Caller pinned deepgram; the speechmatics org row must not be used.
    stt = build_stt(org=org, language="sv", provider="deepgram")
    assert isinstance(stt, deepgram_plugin.STT)


def test_build_tts_org_incapable_with_fallback_uses_house_only(
    captured_plugins,
) -> None:
    """Org elevenlabs row can't speak 'th' (Cartesia-only); fallback_enabled
    is consent to reroute, the BYO instance is skipped entirely and the
    house chain (Cartesia only, for 'th') is returned."""
    org = ResolvedLayer(
        provider="elevenlabs", api_key="org-key", params={}, fallback_enabled=True
    )
    tts = build_tts(org, language="th")
    assert "elevenlabs" not in captured_plugins
    assert len(captured_plugins["cartesia"]) == 1
    assert "api_key" not in captured_plugins["cartesia"][0].kwargs
    assert tts is not None


def test_build_tts_org_incapable_without_fallback_raises(captured_plugins) -> None:
    """Same incapable org row, but fallback_enabled=False: no consent to
    reroute, so this is a hard error naming the provider and language."""
    org = ResolvedLayer(
        provider="elevenlabs", api_key="org-key", params={}, fallback_enabled=False
    )
    with pytest.raises(ProviderKeyError, match="elevenlabs") as exc_info:
        build_tts(org, language="th")
    assert "th" in str(exc_info.value)
    assert "elevenlabs" not in captured_plugins


def test_fallback_enabled_wraps_house_after_byo(captured_plugins) -> None:
    org = ResolvedLayer(
        provider="cartesia", api_key="org-key", params={}, fallback_enabled=True
    )
    build_tts(org, voice_id_override=None)
    # two cartesia constructions: BYO first, house second, wrapped in a FallbackAdapter
    assert len(captured_plugins["cartesia"]) == 2
    assert captured_plugins["cartesia"][0].kwargs["api_key"] == "org-key"
    assert "api_key" not in captured_plugins["cartesia"][1].kwargs


async def test_resolve_org_configs_rejects_unsafe_llm_base_url(async_session) -> None:
    """The call-time SSRF guard runs inside resolve_org_configs (off the event
    loop), not inside org_llm, a stored base_url pointing at cloud metadata
    must raise ProviderKeyError rather than build an LLM against it."""
    org_id = uuid.uuid4()
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="llm",
            provider="openai-compatible",
            params={"base_url": "https://169.254.169.254/v1", "model": "m"},
            is_active=True,
        )
    )
    await async_session.commit()

    with pytest.raises(ProviderKeyError):
        await resolve_org_configs(org_id)


async def test_resolve_org_configs_canonicalizes_safe_llm_base_url(
    async_session,
) -> None:
    org_id = uuid.uuid4()
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="llm",
            provider="openai-compatible",
            params={"base_url": "https://api.openai.com/v1/", "model": "m"},
            is_active=True,
        )
    )
    await async_session.commit()

    resolved = await resolve_org_configs(org_id)
    assert resolved["llm"].params["base_url"] == "https://api.openai.com/v1"


def test_decrypt_llm_metadata_roundtrip(monkeypatch) -> None:
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())
    from hailhq.core.provider_config import provider_cipher

    enc = provider_cipher().encrypt("sk-secret")
    out = decrypt_llm_metadata(
        {"base_url": "https://x.example/v1", "api_key_enc": enc, "model": "m"}
    )
    assert out == {
        "base_url": "https://x.example/v1",
        "api_key": "sk-secret",
        "model": "m",
    }
    # legacy plaintext passthrough
    legacy = {"base_url": "https://x.example/v1", "api_key": "pk", "model": "m"}
    assert decrypt_llm_metadata(dict(legacy)) == legacy
    assert decrypt_llm_metadata(None) is None


@pytest.mark.parametrize("gemini_voice", ["Charon", "Kore"])
def test_inherited_voice_starts_with_the_configured_gemini_voice(
    monkeypatch, captured_plugins, gemini_voice
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "gemini_voice_id", gemini_voice)
    assert build_tts(language="en")._tts_instances[0].label == "gemini"
    assert captured_plugins["gemini"][0].kwargs == {
        "model": "gemini-3.8-flash-tts",
        "voice_name": gemini_voice,
        "vertexai": True,
        "project": "hail-speech",
        "location": settings.google_cloud_location,
    }
    workspace = ResolvedLayer("gemini", "workspace-key", {}, False)
    build_tts(workspace, language="en")
    assert captured_plugins["gemini"][-1].kwargs["voice_name"] == gemini_voice
    build_tts(
        workspace, voice_id_override="Charon", language="en", voice_provider="gemini"
    )
    assert captured_plugins["gemini"][-1].kwargs["voice_name"] == "Charon"
    build_tts(voice_id_override="legacy-voice", language="en")
    assert [c.kwargs["voice"] for c in captured_plugins["cartesia"][-2:]] == [
        "legacy-voice",
        "house-voice",
    ]
    build_tts(language="fr")
    assert captured_plugins["cartesia"][-1].kwargs["language"] == "fr"


def test_explicit_charon_works_when_gemini_is_the_only_house_provider(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "gemini_voice_id", "Kore")
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    chain = build_tts(
        voice_id_override="Charon", language="en", voice_provider="gemini"
    )
    assert chain.label == "gemini"
    assert captured_plugins["gemini"][-1].kwargs["voice_name"] == "Charon"


@pytest.mark.parametrize(
    ("voice", "provider", "field", "backups", "eleven_voice"),
    [
        # Charon is male: the male approved voice backs it up first. The
        # configured ElevenLabs voice stays as one more backup.
        (
            "Charon",
            "gemini",
            "voice_name",
            ["elevenlabs", "cartesia", "xai", "elevenlabs"],
            next(
                v.voice_id
                for v in approved_voices.APPROVED_VOICES["en"]
                if v.gender == "male"
            ),
        ),
        # Hail does not know this voice's gender: the order stays.
        (
            "ara",
            "xai",
            "voice",
            ["cartesia", "elevenlabs", "gemini"],
            "eleven-house-voice",
        ),
    ],
)
def test_explicit_preset_voice_leads_the_house_chain(
    monkeypatch, captured_plugins, voice, provider, field, backups, eleven_voice
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "gemini_voice_id", "Kore")
    monkeypatch.setattr(settings, "xai_api_key", "house-xai")
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "eleven-house-voice")

    chain = build_tts(voice_id_override=voice, language="en", voice_provider=provider)

    assert [item.label for item in chain._tts_instances] == [provider, *backups]
    assert captured_plugins[provider][0].kwargs[field] == voice
    assert captured_plugins["cartesia"][0].kwargs["voice"] == "house-voice"
    assert captured_plugins["elevenlabs"][0].kwargs["voice_id"] == eleven_voice


def test_explicit_preset_voice_without_its_key_uses_house_defaults(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "assemblyai_api_key", "")

    constructor = Mock()
    monkeypatch.setattr(pipeline.assemblyai_plugin, "TTS", constructor)

    chain = build_tts(
        voice_id_override="aai-audrey", language="en", voice_provider="assemblyai"
    )
    assert chain.label == "cartesia"
    constructor.assert_not_called()
    assert captured_plugins["cartesia"][0].kwargs["voice"] == "house-voice"


@pytest.mark.parametrize(
    ("provider", "setting", "field", "default_voice"),
    [
        ("gemini", "google_cloud_project", "voice_name", "Kore"),
        ("xai", "xai_api_key", "voice", "ara"),
        ("assemblyai", "assemblyai_api_key", "voice", "aai-audrey"),
    ],
)
@pytest.mark.parametrize("voice", [None, "legacy-voice", "Charon", "ara", "aai-audrey"])
def test_preset_only_host_speaks_any_english_call(
    monkeypatch, captured_plugins, provider, setting, field, default_voice, voice
):
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "gemini_voice_id", "Kore")
    monkeypatch.setattr(settings, setting, "house-speech")

    class AssemblyAI:
        label = "assemblyai"
        num_channels = 1
        sample_rate = 24000
        capabilities = SimpleNamespace(streaming=False, aligned_transcript=False)
        # No pause mark of its own.
        markup = SimpleNamespace(convert=lambda text: text)

        def __init__(self, **kwargs):
            captured_plugins.setdefault("assemblyai", []).append(Captured(kwargs))

        def on(self, *args, **kwargs):
            pass

    monkeypatch.setattr(pipeline.assemblyai_plugin, "TTS", AssemblyAI)

    owner = _OWNERS.get(voice)
    chain = build_tts(voice_id_override=voice, language="en", voice_provider=owner)
    assert chain.label == provider
    own_voice = owner == provider
    spoken = captured_plugins[provider][-1].kwargs[field]
    assert spoken == (voice if own_voice else default_voice)


@pytest.mark.parametrize(
    ("setting", "value"),
    [("xai_api_key", "house-xai"), ("assemblyai_api_key", "house-aai")],
)
def test_preset_only_host_names_the_language_it_cannot_speak(
    monkeypatch, setting, value
):
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, setting, value)

    with pytest.raises(ProviderKeyError, match="cannot speak language 'uk'"):
        build_tts(language="uk")


def test_gemini_only_host_names_the_language_it_cannot_speak(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")

    with pytest.raises(ProviderKeyError, match="cannot speak language 'uk'"):
        build_tts(language="uk")


def test_preset_only_host_that_cannot_build_its_speech_says_so(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "test-project")
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setenv("GOOGLE_VERTEX_BASE_URL", "https://vertex.example.test")

    with pytest.raises(ProviderKeyError, match="could not be set up"):
        build_tts(language="en")


def test_workspace_gemini_can_fall_back_to_house_credentials(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    org = ResolvedLayer("gemini", "customer-key", {}, True)
    customer, house = build_tts(org, language="en")._tts_instances
    assert customer.label == "gemini"
    assert captured_plugins["gemini"][0].kwargs["api_key"] == "customer-key"
    assert captured_plugins["gemini"][0].kwargs["vertexai"] is False
    assert house.label == "gemini"
    assert captured_plugins["gemini"][-1].kwargs["project"] == "hail-speech"
    assert "api_key" not in captured_plugins["gemini"][-1].kwargs


def test_workspace_gemini_tries_a_different_vendor_before_house_gemini(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    org = ResolvedLayer("gemini", "customer-key", {}, True)
    customer, cartesia, house = build_tts(org, language="en")._tts_instances
    assert customer.label == "gemini"
    assert captured_plugins["gemini"][0].kwargs["api_key"] == "customer-key"
    assert captured_plugins["gemini"][0].kwargs["vertexai"] is False
    assert cartesia.label == "cartesia"
    assert house.label == "gemini"
    assert captured_plugins["gemini"][-1].kwargs["project"] == "hail-speech"


@pytest.mark.parametrize("fallback", [False, True])
def test_workspace_gemini_does_not_receive_a_legacy_voice_id(
    monkeypatch, captured_plugins, fallback
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    org = ResolvedLayer("gemini", None, {"voice_id": "Charon"}, fallback)

    chain = build_tts(org, voice_id_override="saved-legacy", language="en")

    # A row on Hail's key is one of Hail's voices: the call's voice leads.
    assert chain._tts_instances[0].label == "cartesia"
    assert captured_plugins["cartesia"][0].kwargs["voice"] == "saved-legacy"
    assert {c.kwargs["voice_name"] for c in captured_plugins["gemini"]} == {"Charon"}


def test_workspace_gemini_uses_an_explicit_per_call_voice(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    org = ResolvedLayer("gemini", None, {"voice_id": "Charon"}, False)

    chain = build_tts(
        org, "Kore", "en", voice_id_explicit=True, voice_provider="gemini"
    )

    assert chain._tts_instances[0].label == "gemini"
    assert captured_plugins["gemini"][0].kwargs["voice_name"] == "Kore"


@pytest.mark.parametrize(
    ("voice_id", "spoken"),
    [
        ("Charon", None),
        ("21m00Tcm4TlvDq8ikWAM", "21m00Tcm4TlvDq8ikWAM"),
        (
            "228fca29-3a0a-435c-8728-5cb483251068",
            "228fca29-3a0a-435c-8728-5cb483251068",
        ),
    ],
)
def test_workspace_gemini_language_fallback_keeps_the_chosen_voice(
    monkeypatch, captured_plugins, voice_id, spoken
):
    org = ResolvedLayer("gemini", "workspace", {"voice_id": "Charon"}, True)
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "eleven-house-voice")

    chain = build_tts(
        org,
        voice_id,
        "uk",
        voice_id_explicit=True,
        voice_provider=_OWNERS.get(voice_id),
    )

    labels = ["cartesia", "elevenlabs"] * (2 if spoken else 1)
    assert [item.label for item in chain._tts_instances] == labels
    cartesia = captured_plugins["cartesia"][0].kwargs["voice"]
    elevenlabs = captured_plugins["elevenlabs"][0].kwargs["voice_id"]
    assert cartesia == (spoken or "house-voice")
    assert elevenlabs == (spoken or "eleven-house-voice")


@pytest.mark.parametrize("provider", ["cartesia", "elevenlabs"])
def test_fallback_honors_a_voice_with_a_known_provider(
    monkeypatch, captured_plugins, provider
):
    voice = "configured-french-voice"
    org = ResolvedLayer("gemini", "workspace", {"voice_id": "Charon"}, True)
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "eleven-house-voice")
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "uk": (
                ApprovedVoice(
                    provider=provider,
                    voice_id=voice,
                    gender="female",
                    reason="Ukrainian",
                ),
            )
        },
    )

    chain = build_tts(org, voice, "uk", voice_id_explicit=True)
    field = "voice" if provider == "cartesia" else "voice_id"
    default = "house-voice" if provider == "cartesia" else "eleven-house-voice"

    assert chain._tts_instances[0].label == provider
    # Each voice is set up once, in the order of the chain.
    assert [item.kwargs[field] for item in captured_plugins[provider]] == [
        voice,
        default,
    ]


@pytest.mark.parametrize(
    ("provider", "voice", "model"),
    [("assemblyai", "aai-audrey", "assemblyai-tts-1"), ("xai", "ara", None)],
)
def test_workspace_uses_native_tts_with_the_workspace_key(
    monkeypatch, provider, voice, model
):
    constructor = Mock()
    monkeypatch.setattr(
        import_module(f"livekit.plugins.{provider}"), "TTS", constructor
    )
    org = ResolvedLayer(provider, "workspace-key", {"voice_id": voice}, False)

    speaker = build_tts(org, language="en")
    # Only Cartesia reads <spell> tags: other voices get the text without them.
    assert isinstance(speaker, WithoutSpellTags)
    assert speaker._wrapped is constructor.return_value
    expected = {"api_key": "workspace-key", "voice": voice, "language": "en"}
    if provider == "xai":
        expected["tokenizer"] = ANY
    if model is not None:
        expected["model"] = model
    constructor.assert_called_once_with(**expected)


def test_invalid_assembly_voice_uses_a_house_voice_only_with_consent(
    captured_plugins,
):
    strict = ResolvedLayer("assemblyai", "workspace-key", {}, False)
    with pytest.raises(ValueError, match="voice"):
        build_tts(strict, " ", "en", voice_id_explicit=True)

    consent = ResolvedLayer("assemblyai", "workspace-key", {}, True)
    assert build_tts(consent, " ", "en", voice_id_explicit=True).label == "cartesia"
    assert captured_plugins["cartesia"][0].kwargs["voice"] == "house-voice"


def test_explicit_workspace_voice_keeps_its_legacy_fallback_order(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    org = ResolvedLayer("cartesia", "workspace", {"voice_id": "saved"}, True)

    chain = build_tts(org, language="en")
    assert [provider.label for provider in chain._tts_instances] == [
        "cartesia",
        "cartesia",
        "elevenlabs",
        "gemini",
    ]


@pytest.mark.parametrize("fallback", [False, True])
def test_missing_house_xai_key_uses_other_house_speech(
    monkeypatch, captured_plugins, fallback
):
    monkeypatch.setattr(settings, "xai_api_key", "")
    org = ResolvedLayer("xai", None, {"voice_id": "ara"}, fallback)

    assert build_tts(org, language="en").label == "cartesia"
    assert captured_plugins["cartesia"][0].kwargs["voice"] == "house-voice"


@pytest.mark.parametrize(
    ("voice", "spoken"),
    [("chosen-cartesia-voice", "chosen-cartesia-voice"), ("ara", "house-voice")],
)
def test_missing_house_xai_key_keeps_the_chosen_voice(
    monkeypatch, captured_plugins, voice, spoken
):
    monkeypatch.setattr(settings, "xai_api_key", "")
    org = ResolvedLayer("xai", None, {}, False)

    build_tts(
        org, voice, "en", voice_id_explicit=True, voice_provider=_OWNERS.get(voice)
    )

    assert captured_plugins["cartesia"][0].kwargs["voice"] == spoken


def test_workspace_xai_key_without_consent_keeps_its_error(monkeypatch):
    org = ResolvedLayer("xai", " ", {"voice_id": "ara"}, False)
    with pytest.raises(ValueError, match="No workspace or Hail key"):
        build_tts(org, language="en")


@pytest.fixture()
def xai_only(monkeypatch):
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "xai_api_key", "house-xai")


def test_keyless_legacy_row_speaks_with_any_house_voice(xai_only, captured_plugins):
    org = ResolvedLayer("cartesia", None, {"voice_id": "saved"}, False)

    assert build_tts(org, language="en").label == "xai"


def test_workspace_row_gets_every_house_voice_as_backup(
    xai_only, monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    org = ResolvedLayer("cartesia", "workspace", {}, True)

    chain = build_tts(org, language="en")

    assert [item.label for item in chain._tts_instances] == [
        "cartesia",
        "gemini",
        "xai",
    ]


def test_two_house_presets_back_each_other_up(xai_only, monkeypatch, captured_plugins):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")

    chain = build_tts(voice_id_override="ara", language="en", voice_provider="xai")

    assert [item.label for item in chain._tts_instances] == ["xai", "gemini"]
    assert captured_plugins["xai"][0].kwargs["voice"] == "ara"


def test_house_backed_preset_row_is_not_repeated_in_its_backups(
    xai_only, monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    org = ResolvedLayer("xai", None, {}, True)

    chain = build_tts(org, language="en")

    assert [item.label for item in chain._tts_instances] == ["xai", "gemini"]


def test_unknown_voice_keeps_the_default_voice_as_last_backup(captured_plugins):
    chain = build_tts(voice_id_override="voice-from-another-provider", language="en")

    assert [item.label for item in chain._tts_instances] == ["cartesia", "cartesia"]
    assert [item.kwargs["voice"] for item in captured_plugins["cartesia"]] == [
        "voice-from-another-provider",
        "house-voice",
    ]


def test_inherited_non_english_call_starts_with_charon(monkeypatch, captured_plugins):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")

    chain = build_tts(language="fr")

    assert [item.label for item in chain._tts_instances] == ["gemini", "cartesia"]
    assert captured_plugins["gemini"][0].kwargs["voice_name"] == "Charon"
    # Gemini does not speak Ukrainian: Hail's other voices speak it.
    assert build_tts(language="uk").label == "cartesia"


@pytest.mark.parametrize(
    ("provider", "setting", "language", "sent"),
    [
        ("xai", "xai_api_key", "es", "es-MX"),
        ("xai", "xai_api_key", "fr", "fr"),
        ("assemblyai", "assemblyai_api_key", "fr", "fr"),
    ],
)
def test_preset_speech_gets_the_call_language(
    monkeypatch, provider, setting, language, sent
):
    constructor = Mock()
    monkeypatch.setattr(
        import_module(f"livekit.plugins.{provider}"), "TTS", constructor
    )
    org = ResolvedLayer(provider, "workspace-key", {}, False)

    build_tts(org, language=language)

    assert constructor.call_args.kwargs["language"] == sent


def test_workspace_preset_does_not_speak_another_providers_voice(monkeypatch):
    constructor = Mock()
    monkeypatch.setattr(import_module("livekit.plugins.xai"), "TTS", constructor)
    org = ResolvedLayer("xai", "workspace-key", {"voice_id": "rex"}, False)

    build_tts(org, "Charon", "en", voice_id_explicit=True, voice_provider="gemini")

    assert constructor.call_args.kwargs["voice"] == "rex"


def test_a_call_without_a_lookup_still_knows_the_saved_preset_voices(
    xai_only, monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")

    chain = build_tts(voice_id_override="ara", language="en")

    assert [item.label for item in chain._tts_instances] == ["xai", "gemini"]
    assert captured_plugins["xai"][0].kwargs["voice"] == "ara"


def test_legacy_workspace_row_does_not_speak_a_preset_voice(captured_plugins):
    org = ResolvedLayer("cartesia", "workspace-key", {"voice_id": "row-voice"}, False)

    build_tts(org, "rex", "en", voice_id_explicit=True, voice_provider="xai")

    assert captured_plugins["cartesia"][0].kwargs["voice"] == "row-voice"


def test_legacy_row_with_fallback_keeps_the_preset_voice_for_the_house_chain(
    xai_only, monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    org = ResolvedLayer("cartesia", "workspace-key", {"voice_id": "row-voice"}, True)

    chain = build_tts(org, "rex", "en", voice_id_explicit=True, voice_provider="xai")

    # The workspace's own provider keeps its own voice; it cannot speak "rex".
    assert captured_plugins["cartesia"][0].kwargs["api_key"] == "workspace-key"
    assert captured_plugins["cartesia"][0].kwargs["voice"] == "row-voice"
    assert chain._tts_instances[1].label == "xai"
    assert captured_plugins["xai"][0].kwargs["voice"] == "rex"


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize(
    ("row_provider", "voice_provider"),
    [("cartesia", "elevenlabs"), ("elevenlabs", "cartesia"), ("gemini", "cartesia")],
)
def test_workspace_key_speaks_its_own_voice_when_the_voice_is_another_providers(
    captured_plugins, row_provider, voice_provider, explicit
):
    row_voice = "Kore" if row_provider == "gemini" else "row-voice"
    org = ResolvedLayer(row_provider, "workspace-key", {"voice_id": row_voice}, False)

    build_tts(
        org,
        "other-voice",
        "en",
        voice_id_explicit=explicit,
        voice_provider=voice_provider,
    )

    kwargs = captured_plugins[row_provider][0].kwargs
    assert row_voice in kwargs.values()
    assert "other-voice" not in kwargs.values()


def test_workspace_key_backup_speaks_the_other_providers_voice(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    org = ResolvedLayer("cartesia", "workspace-key", {"voice_id": "row-voice"}, True)

    build_tts(
        org, "eleven-voice", "en", voice_id_explicit=True, voice_provider="elevenlabs"
    )

    assert captured_plugins["cartesia"][0].kwargs["voice"] == "row-voice"
    assert captured_plugins["elevenlabs"][0].kwargs["voice_id"] == "eleven-voice"


@pytest.mark.parametrize("voice_provider", [None, "cartesia"])
def test_workspace_key_speaks_a_voice_of_its_own_provider(
    captured_plugins, voice_provider
):
    org = ResolvedLayer("cartesia", "workspace-key", {"voice_id": "row-voice"}, False)

    build_tts(
        org, "custom-voice", "en", voice_id_explicit=True, voice_provider=voice_provider
    )

    assert captured_plugins["cartesia"][0].kwargs["voice"] == "custom-voice"


@pytest.mark.parametrize(("explicit", "fallback"), [(False, True), (True, False)])
def test_row_on_hails_key_leads_with_the_chosen_preset_voice(
    xai_only, monkeypatch, captured_plugins, explicit, fallback
):
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    org = ResolvedLayer("cartesia", None, {"voice_id": "row-voice"}, fallback)

    chain = build_tts(
        org, "rex", "en", voice_id_explicit=explicit, voice_provider="xai"
    )

    # Whatever the backup setting, Hail's voices back the chosen voice up.
    assert [item.label for item in chain._tts_instances][:2] == ["xai", "cartesia"]
    assert captured_plugins["xai"][0].kwargs["voice"] == "rex"


def test_row_on_hails_key_uses_its_voice_when_the_call_has_none(captured_plugins):
    org = ResolvedLayer("cartesia", None, {"voice_id": "row-voice"}, False)

    chain = build_tts(org, language="en")

    assert chain._tts_instances[0].label == "cartesia"
    voices = [c.kwargs["voice"] for c in captured_plugins["cartesia"]]
    # Built in the order of the chain: the row's voice first.
    assert voices == ["row-voice", "house-voice"]


def test_a_voice_id_that_is_not_text_does_not_break_the_lookup():
    assert default_voice_owner(42) is None


async def test_a_voice_id_that_is_not_text_has_no_owner():
    assert await preset_voice_owner(42) is None


@pytest.mark.parametrize("module", ["agent", "browser", "pipeline"])
def test_calls_never_load_voice_lists(module):
    """The provider is saved with the voice; a live call never lists voices."""
    source = inspect.getsource(import_module(f"hailhq.voicebot.{module}"))
    for name in ("preset_voices", "preset_voice_owner", "is_preset_voice"):
        assert name not in source


def test_a_call_with_no_voice_speaks_the_first_approved_voice(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "es": (
                ApprovedVoice(
                    provider="elevenlabs",
                    voice_id="regina",
                    gender="female",
                    reason="r",
                ),
            )
        },
    )

    chain = build_tts(language="es")

    assert chain._tts_instances[0].label == "elevenlabs"
    assert chain._tts_instances[0].kwargs["voice_id"] == "regina"
    # Each voice is set up once, in the order of the chain.
    assert [c.kwargs for c in captured_plugins["elevenlabs"]] == [
        i.kwargs for i in chain._tts_instances if i.label == "elevenlabs"
    ]
    # A language with no approved voice keeps Hail's default voice.
    assert build_tts(language="fr")._tts_instances[0].label == "cartesia"


def test_a_call_with_no_voice_keeps_its_gender_in_another_language(
    monkeypatch, captured_plugins
):
    """A call with no voice of its own that moves into another language
    keeps the gender of the voice it started with, where the language has a
    voice of it; without one, the language's first voice."""
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")

    def voice(voice_id, gender):
        return ApprovedVoice(
            provider="elevenlabs", voice_id=voice_id, gender=gender, reason="r"
        )

    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "en": (voice("ada", "female"),),
            "es": (voice("mateo", "male"), voice("regina", "female")),
            "de": (voice("jonas", "male"),),
        },
    )

    started = inherited_voice_gender("en")
    assert started == "female"
    chain = build_tts(language="es", keep_gender=started)
    assert chain._tts_instances[0].kwargs["voice_id"] == "regina"
    assert (
        build_tts(language="de", keep_gender=started)
        ._tts_instances[0]
        .kwargs["voice_id"]
        == "jonas"
    )
    # A call with its own voice keeps the rules for that voice.
    chain = build_tts(
        None, "mateo", "es", voice_provider="elevenlabs", keep_gender="female"
    )
    assert chain._tts_instances[0].kwargs["voice_id"] == "mateo"
    # A call on the workspace's own key starts with the workspace's voice:
    # Hail's voice in another language keeps that voice's gender.
    own = ResolvedLayer("elevenlabs", "ws-key", {"voice_id": "mateo"}, True)
    assert inherited_voice_gender("en", own) == "male"
    # Also when that voice stands in for another provider's.
    assert call_voice_gender(own, "ada", "en", "cartesia") == "male"
    assert call_voice_gender(own, "ada", "en", "elevenlabs") == "female"
    # A row without its own key is a choice among Hail's voices.
    assert (
        inherited_voice_gender(
            "en", ResolvedLayer("elevenlabs", None, {"voice_id": "mateo"}, True)
        )
        == "female"
    )


def test_a_voice_that_cannot_speak_the_new_language_keeps_its_gender(
    monkeypatch, captured_plugins
):
    """A call whose own voice cannot speak the language it moved into gets
    Hail's voice for it of the same gender, never the default order."""
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    assert "elevenlabs" not in pipeline.tts_providers_for("th")

    def voice(provider, voice_id, gender):
        return ApprovedVoice(
            provider=provider, voice_id=voice_id, gender=gender, reason="r"
        )

    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "en": (voice("elevenlabs", "ada", "female"),),
            "th": (
                voice("cartesia", "somchai", "male"),
                voice("cartesia", "malee", "female"),
            ),
        },
    )
    started = call_voice_gender(None, "ada", "en", "elevenlabs")
    assert started == "female"

    chain = build_tts(
        None, "ada", "th", voice_provider="elevenlabs", keep_gender=started
    )

    assert chain._tts_instances[0].kwargs["voice"] == "malee"


def test_english_with_gemini_keeps_charon_over_the_approved_voices(
    monkeypatch, captured_plugins
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")

    chain = build_tts(language="en")

    assert chain._tts_instances[0].label == "gemini"


@pytest.mark.parametrize(
    ("gender", "first_backup"),
    [
        # A voice of Charon's gender, made for the language, backs it up first.
        ("male", "elevenlabs"),
        # Only a voice of the other gender: one of unknown gender comes first.
        ("female", "cartesia"),
    ],
)
def test_charon_leads_with_the_approved_voice_of_its_gender_as_first_backup(
    monkeypatch, captured_plugins, gender, first_backup
):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-speech")
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "es": (
                ApprovedVoice(
                    provider="elevenlabs",
                    voice_id="es-voice",
                    gender=gender,
                    reason="r",
                ),
            )
        },
    )

    chain = build_tts(language="es")

    labels = [item.label for item in chain._tts_instances]
    assert labels[:2] == ["gemini", first_backup]
    assert "es-voice" in [c.kwargs["voice_id"] for c in captured_plugins["elevenlabs"]]


def _spoken(instance) -> tuple[str, str]:
    # A voice that does not read <spell> tags is wrapped (WithoutSpellTags).
    kwargs = getattr(instance, "_wrapped", instance).kwargs
    voice = kwargs.get("voice") or kwargs.get("voice_id") or kwargs.get("voice_name")
    return instance.label, voice


@pytest.mark.parametrize(
    ("row", "voice", "provider", "language", "gemini"),
    [
        (None, None, None, "en", True),
        (None, None, None, "es", True),
        (None, None, None, "es", False),
        (None, None, None, "uk", True),
        (None, "picked-voice", "cartesia", "en", True),
        (None, "picked-voice", None, "fr", True),
        (None, "Charon", "gemini", "de", True),
        (("cartesia", {"voice_id": "row-voice"}), None, None, "en", True),
        (("cartesia", {"voice_id": "row-voice"}), "rex", "xai", "en", True),
        (("gemini", {"voice_id": "Charon"}), None, None, "it", True),
        (None, "picked-voice", "elevenlabs", "gu", True),
        (("elevenlabs", {"voice_id": "row-voice"}), None, None, "gu", True),
        (None, "picked-voice", "cartesia", "en", False),
        (None, "rex", "xai", "uk", True),
        (None, "Charon", "gemini", "uk", True),
    ],
)
def test_playback_starts_with_the_voice_a_call_starts_with(
    monkeypatch, captured_plugins, row, voice, provider, language, gemini
):
    monkeypatch.setattr(settings, "xai_api_key", "house-xai")
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "eleven-house-voice")
    monkeypatch.setattr(
        settings, "google_cloud_project", "hail-speech" if gemini else ""
    )
    monkeypatch.setattr(
        approved_voices,
        "APPROVED_VOICES",
        {
            "es": (
                ApprovedVoice(
                    provider="elevenlabs",
                    voice_id="es-voice",
                    gender="female",
                    reason="r",
                ),
            )
        },
    )
    org = ResolvedLayer(row[0], None, row[1], False) if row else None

    tts = build_tts(org, voice, language, voice_provider=provider)
    first = tts._tts_instances[0] if hasattr(tts, "_tts_instances") else tts

    planned = playback_voices(
        row[0] if row else None,
        row[1] if row else None,
        False,
        voice,
        provider,
        language,
    )
    assert planned[0] == _spoken(first)


@pytest.mark.parametrize("bad", ["../voices", "a/b", "x?y=1", "%2e%2e"])
def test_a_voice_id_that_is_not_plain_never_reaches_a_provider(
    captured_plugins, bad
) -> None:
    """A call's voice id that is not a plain id is ignored: the configured
    voice speaks instead. Some providers put the id in a URL path."""
    build_tts(None, voice_id_override=bad)
    for calls in captured_plugins.values():
        for call in calls:
            assert bad not in (
                call.kwargs.get("voice"),
                call.kwargs.get("voice_id"),
            )
    org = ResolvedLayer(
        provider="cartesia",
        api_key="org-key",
        params={"voice_id": bad},
        fallback_enabled=False,
    )
    build_tts(org, voice_id_override=None)
    assert captured_plugins["cartesia"][-1].kwargs.get("voice") != bad
    # A bad call voice falls back to the workspace's own voice.
    own = ResolvedLayer(
        provider="cartesia",
        api_key="org-key",
        params={"voice_id": "brand-voice"},
        fallback_enabled=False,
    )
    build_tts(own, voice_id_override=bad)
    assert captured_plugins["cartesia"][-1].kwargs["voice"] == "brand-voice"
