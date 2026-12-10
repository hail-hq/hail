"""A call's backup voice matches its voice and stays until the call ends."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from google.auth.exceptions import GoogleAuthError
from hailhq.core.approved_voices import APPROVED_VOICES
from hailhq.core.config import settings
from hailhq.core.languages import SUPPORTED_LANGUAGES, tts_providers_for
from hailhq.core.voice_genders import (
    PRESET_BACKUP_VOICES,
    PRESET_VOICE_GENDERS,
    voice_gender,
)
from hailhq.voicebot import pipeline
from hailhq.voicebot.pipeline import (
    ResolvedLayer,
    _CallTTSFallbackAdapter,
    build_tts,
)
from livekit.agents import APIConnectionError
from livekit.agents import tts as agents_tts
from livekit.agents.tts.fallback_adapter import (
    FallbackChunkedStream,
    FallbackSynthesizeStream,
)

_VOICE_FIELD = {
    "cartesia": "voice",
    "elevenlabs": "voice_id",
    "gemini": "voice_name",
    "xai": "voice",
}


@pytest.fixture()
def prod_like(monkeypatch):
    """Gemini on an API key, Cartesia and ElevenLabs with default voices.

    Each built voice keeps its provider and voice, so a test reads the chain.
    Returns every voice set up, in order.
    """
    built: list = []
    monkeypatch.setattr(settings, "gemini_api_key", "house-google")
    monkeypatch.setattr(settings, "google_cloud_project", "")
    monkeypatch.setattr(settings, "gemini_voice_id", "Charon")
    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    monkeypatch.setattr(settings, "cartesia_model", "sonic-3.5")
    monkeypatch.setattr(settings, "cartesia_voice_id", "house-voice")
    monkeypatch.setattr(settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(settings, "elevenlabs_voice_id", "eleven-house-voice")
    monkeypatch.setattr(settings, "xai_api_key", "")
    monkeypatch.setattr(settings, "assemblyai_api_key", "")
    monkeypatch.delenv("GOOGLE_GEMINI_BASE_URL", raising=False)

    def make(provider):
        class Stub:
            num_channels = 1
            sample_rate = 24000

            class capabilities:
                streaming = False
                aligned_transcript = False

            label = provider
            # No pause mark of its own.
            markup = SimpleNamespace(convert=lambda text: text)

            def __init__(self, **kwargs):
                self.provider = provider
                self.voice = kwargs.get(_VOICE_FIELD[provider])
                built.append(self)

            def on(self, *args, **kwargs):
                pass

        return Stub

    monkeypatch.setattr(pipeline.cartesia_plugin, "TTS", make("cartesia"))
    monkeypatch.setattr(pipeline.elevenlabs_plugin, "TTS", make("elevenlabs"))
    monkeypatch.setattr(pipeline.google_plugin.beta, "GeminiTTS", make("gemini"))
    monkeypatch.setattr(pipeline.xai_plugin, "TTS", make("xai"))
    return built


def _genders(chain) -> list[str | None]:
    instances = getattr(chain, "_tts_instances", [chain])
    return [voice_gender(i.provider, i.voice) for i in instances]


@pytest.mark.parametrize("language", sorted(SUPPORTED_LANGUAGES))
def test_charon_is_backed_up_by_a_male_voice_in_every_language(prod_like, language):
    chain = build_tts(language=language)
    genders = _genders(chain)
    providers = tts_providers_for(language)
    if "gemini" not in providers:
        return
    assert chain._tts_instances[0].voice == "Charon"
    if "elevenlabs" in providers:
        # An approved male voice backs Charon up first, never a female one.
        assert genders[1] == "male"
    assert "female" not in genders[: genders.index(None) if None in genders else None]


_APPROVED = [
    (language, voice)
    for language, voices in APPROVED_VOICES.items()
    for voice in voices
]


@pytest.mark.parametrize(
    ("language", "voice"), _APPROVED, ids=[v.voice_id for _, v in _APPROVED]
)
def test_a_chosen_approved_voice_is_backed_up_by_its_gender(prod_like, language, voice):
    chain = build_tts(
        voice_id_override=voice.voice_id,
        language=language,
        voice_provider=voice.provider,
    )
    genders = _genders(chain)
    assert chain._tts_instances[0].voice == voice.voice_id
    assert genders[0] == voice.gender
    assert genders[1] == voice.gender


def _gemini_samples() -> list[tuple[str, str]]:
    # Hail's backup picks, plus the first other voice of each gender.
    picks = PRESET_BACKUP_VOICES["gemini"]
    samples = [(name, gender) for gender, names in picks.items() for name in names]
    taken = {name.casefold() for name, _ in samples}
    for gender in picks:
        samples.append(
            next(
                (name, g)
                for name, g in PRESET_VOICE_GENDERS["gemini"].items()
                if g == gender and name not in taken
            )
        )
    return samples


@pytest.mark.parametrize(("name", "gender"), _gemini_samples())
def test_a_chosen_gemini_voice_is_backed_up_by_its_gender(prod_like, name, gender):
    chain = build_tts(voice_id_override=name, language="en", voice_provider="gemini")
    genders = _genders(chain)
    assert chain._tts_instances[0].voice == name
    assert genders[1] == gender


@pytest.mark.parametrize(
    ("language", "voice"), _APPROVED, ids=[v.voice_id for _, v in _APPROVED]
)
def test_the_configured_default_voice_stays_the_last_backup(prod_like, language, voice):
    # A self-host whose account cannot use Hail's picks still has a voice.
    chain = build_tts(
        voice_id_override=voice.voice_id,
        language=language,
        voice_provider=voice.provider,
    )
    eleven = [i.voice for i in chain._tts_instances if i.provider == "elevenlabs"]
    assert eleven[-1] == "eleven-house-voice"
    assert len(eleven) == len(set(eleven))


def test_a_voice_of_unknown_gender_keeps_the_default_backups(prod_like):
    chain = build_tts(
        voice_id_override="customer-voice", language="en", voice_provider="cartesia"
    )
    voices = [i.voice for i in chain._tts_instances]
    assert voices == ["customer-voice", "house-voice", "eleven-house-voice", "Charon"]


def test_a_gemini_voice_that_cannot_start_the_call_does_not_pick_backups(
    prod_like, monkeypatch
):
    def broken(**_):
        raise GoogleAuthError("no credentials")

    monkeypatch.setattr(pipeline.google_plugin.beta, "GeminiTTS", broken)
    chain = build_tts(language="fr")
    voices = [i.voice for i in chain._tts_instances]
    # Hail's default voices start the call: their backups keep the defaults.
    assert voices == ["house-voice", "eleven-house-voice"]


def test_a_gemini_voice_saved_without_its_provider_speaks_in_gemini(prod_like):
    # A Gemini name such as Kore belongs to Gemini, not to Cartesia or
    # ElevenLabs: the call speaks it and backs it up with its gender.
    gemini_name = PRESET_BACKUP_VOICES["gemini"]["female"][0]
    chain = build_tts(voice_id_override=gemini_name, language="en")
    first = chain._tts_instances[0]
    assert (first.provider, first.voice) == ("gemini", gemini_name)
    assert _genders(chain)[1] == "female"


def test_an_unlisted_voice_with_no_provider_has_no_gender(prod_like):
    # It goes to Cartesia and ElevenLabs, which do not know its gender.
    chain = build_tts(voice_id_override="customer-voice", language="en")
    voices = [i.voice for i in chain._tts_instances]
    assert voices[:2] == ["customer-voice", "customer-voice"]
    assert "eleven-house-voice" in voices


def test_a_workspace_call_backs_up_the_voice_it_chose(prod_like):
    male = next(v for v in APPROVED_VOICES["en"] if v.gender == "male")
    org = ResolvedLayer("cartesia", "workspace-key", {"voice_id": "row-voice"}, True)
    chain = build_tts(
        org,
        male.voice_id,
        "en",
        voice_id_explicit=True,
        voice_provider="elevenlabs",
    )
    # Hail's ElevenLabs backup has the chosen voice's gender.
    backups = [
        i.voice
        for i in chain._tts_instances[1:]
        if i.provider == "elevenlabs"
        and i.voice not in (male.voice_id, "eleven-house-voice")
    ]
    assert backups
    assert all(voice_gender("elevenlabs", voice) == "male" for voice in backups)


def test_a_workspace_voice_keeps_its_gender_when_the_chosen_voice_is_last(
    prod_like,
):
    # The workspace key speaks its own female voice; the chosen Gemini voice
    # is the last of Hail's backups, so the others follow the workspace's.
    female = next(v for v in APPROVED_VOICES["en"] if v.gender == "female")
    male_pick = PRESET_BACKUP_VOICES["gemini"]["male"][0]
    org = ResolvedLayer(
        "elevenlabs", "workspace-key", {"voice_id": female.voice_id}, True
    )
    chain = build_tts(
        org, male_pick, "en", voice_id_explicit=True, voice_provider="gemini"
    )
    backups = [
        i
        for i in chain._tts_instances[1:]
        if i.provider == "elevenlabs" and i.voice != "eleven-house-voice"
    ]
    assert backups
    assert all(voice_gender("elevenlabs", i.voice) == "female" for i in backups)


def test_when_gemini_cannot_start_the_call_its_approved_voice_does(
    prod_like, monkeypatch
):
    def broken(**_):
        raise GoogleAuthError("no credentials")

    monkeypatch.setattr(pipeline.google_plugin.beta, "GeminiTTS", broken)
    chain = build_tts(language="es")
    # The same voice the call gets where Gemini does not speak at all.
    assert chain._tts_instances[0].voice == APPROVED_VOICES["es"][0].voice_id


def test_a_workspace_voice_keeps_its_copy_on_hails_key(prod_like):
    org = ResolvedLayer("gemini", "workspace-key", {"voice_id": "Kore"}, True)
    chain = build_tts(org, language="en")
    instances = chain._tts_instances
    # Hail's Gemini backs up the workspace's Kore with Kore.
    assert [(i.provider, i.voice) for i in instances][-2] == ("gemini", "Kore")
    # The configured ElevenLabs voice is the last backup.
    assert (instances[-1].provider, instances[-1].voice) == (
        "elevenlabs",
        "eleven-house-voice",
    )
    assert _genders(chain)[1] in ("female", None)


def _assert_only_chain_voices_were_set_up(chain, built) -> None:
    # Each voice set up holds a connection to its provider: one left out of
    # the chain would never be closed.
    instances = getattr(chain, "_tts_instances", [chain])
    # Each voice is set up once, in the order of the chain.
    # A voice that cannot read spelling tags is set up inside a wrapper.
    inner = [getattr(i, "_wrapped", i) for i in instances]
    assert [id(i) for i in built] == [id(i) for i in inner]


@pytest.mark.parametrize("language", sorted(SUPPORTED_LANGUAGES))
def test_a_call_with_no_voice_sets_up_only_its_chain(prod_like, language):
    chain = build_tts(language=language)
    _assert_only_chain_voices_were_set_up(chain, prod_like)


@pytest.mark.parametrize(
    ("language", "voice"), _APPROVED, ids=[v.voice_id for _, v in _APPROVED]
)
def test_a_chosen_voice_sets_up_only_its_chain(prod_like, language, voice):
    chain = build_tts(
        voice_id_override=voice.voice_id,
        language=language,
        voice_provider=voice.provider,
    )
    _assert_only_chain_voices_were_set_up(chain, prod_like)


@pytest.mark.parametrize("language", ["en", "es", "fr"])
def test_a_voice_that_cannot_start_the_call_sets_up_only_the_chain(
    prod_like, monkeypatch, language
):
    def broken(**_):
        raise GoogleAuthError("no credentials")

    monkeypatch.setattr(pipeline.google_plugin.beta, "GeminiTTS", broken)
    chain = build_tts(language=language)
    _assert_only_chain_voices_were_set_up(chain, prod_like)


def test_a_voice_of_no_known_provider_sets_up_only_its_chain(prod_like, monkeypatch):
    # Only Gemini speaks, and the chosen voice names no provider: the chain
    # starts on another Gemini voice, and only that voice is set up.
    monkeypatch.setattr(settings, "cartesia_api_key", "")
    monkeypatch.setattr(settings, "eleven_api_key", "")
    female = next(v for v in APPROVED_VOICES["en"] if v.gender == "female")
    chain = build_tts(voice_id_override=female.voice_id, language="en")
    _assert_only_chain_voices_were_set_up(chain, prod_like)


def test_a_workspace_voice_sets_up_only_its_chain(prod_like):
    org = ResolvedLayer("gemini", "workspace-key", {"voice_id": "Kore"}, True)
    chain = build_tts(org, language="en")
    _assert_only_chain_voices_were_set_up(chain, prod_like)


# The speech chain itself: a voice that failed is not used again.


class _Voice(agents_tts.TTS):
    def __init__(
        self,
        name: str,
        *,
        fails: int = 0,
        always_fails: bool = False,
        fail_on: frozenset[int] = frozenset(),
        drop_on: frozenset[int] = frozenset(),
    ):
        super().__init__(
            capabilities=agents_tts.TTSCapabilities(streaming=False),
            sample_rate=16000,
            num_channels=1,
        )
        self.name = name
        self.fails = fails
        self.always_fails = always_fails
        self.fail_on = fail_on
        # Requests where the voice speaks part of the sentence, then drops.
        self.drop_on = drop_on
        self.calls = 0
        self.served = 0

    def synthesize(self, text, *, conn_options=None):
        return _Speech(tts=self, input_text=text, conn_options=conn_options)


class _Speech(agents_tts.ChunkedStream):
    async def _run(self, output_emitter) -> None:
        voice = self._tts
        voice.calls += 1
        if (
            voice.always_fails
            or voice.calls <= voice.fails
            or voice.calls in voice.fail_on
        ):
            raise APIConnectionError(f"{voice.name} is down", retryable=False)
        voice.served += 1
        output_emitter.initialize(
            request_id="r", sample_rate=16000, num_channels=1, mime_type="audio/pcm"
        )
        output_emitter.push(b"\0\0" * 1600)
        if voice.calls in voice.drop_on:
            output_emitter.flush()
            await asyncio.sleep(0.01)
            raise APIConnectionError(f"{voice.name} dropped", retryable=False)


async def _say(adapter, text: str, *, streamed: bool) -> None:
    if streamed:
        stream = adapter.stream()
        stream.push_text(text)
        stream.end_input()
        async with stream:
            async for _ in stream:
                pass
    else:
        async with adapter.synthesize(text) as stream:
            async for _ in stream:
                pass
    # Room for a background check of the failed voice, if one started.
    await asyncio.sleep(0.05)


@pytest.mark.parametrize("streamed", [False, True])
async def test_the_call_stays_on_the_backup_after_one_failure(streamed):
    first = _Voice("first", fails=1)
    backup = _Voice("backup")
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        for _ in range(3):
            await _say(adapter, "Hello there.", streamed=streamed)
    finally:
        await adapter.aclose()

    # The first voice failed once and was never asked again, not even in
    # the background, so it never comes back during the call.
    assert first.calls == 1
    assert first.served == 0
    assert backup.served == 3
    assert adapter._status[0].available is False


@pytest.mark.parametrize("streamed", [False, True])
async def test_when_only_the_backups_failed_since_speech_they_go_first(streamed):
    # The first voice fails and a backup takes over; later the backup fails.
    first = _Voice("first", fails=1)
    backup = _Voice("backup", fail_on=frozenset({2}))
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        await _say(adapter, "Hello there.", streamed=streamed)
        with pytest.raises(APIConnectionError):
            await _say(adapter, "How can I help?", streamed=streamed)
        await _say(adapter, "Are you there?", streamed=streamed)
    finally:
        await adapter.aclose()

    assert first.calls == 1
    assert backup.served == 2


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_short_outage_before_anything_is_said_keeps_the_calls_voice(
    streamed,
):
    # Every voice fails at the start of the call, before the caller heard
    # any of them: the call's own voice is tried again first.
    first = _Voice("first", fails=1)
    backup = _Voice("backup", fails=1)
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        with pytest.raises(APIConnectionError):
            await _say(adapter, "Hello there.", streamed=streamed)
        await _say(adapter, "Hello there.", streamed=streamed)
        await _say(adapter, "How can I help?", streamed=streamed)
    finally:
        await adapter.aclose()

    assert first.served == 2
    assert backup.served == 0


@pytest.mark.parametrize("streamed", [False, True])
async def test_one_sentence_every_voice_rejects_keeps_the_calls_voice(streamed):
    # The caller heard the call's voice; then every voice rejects the same
    # sentence. The sentence was the cause, not the call's voice.
    first = _Voice("first", fail_on=frozenset({2}))
    backup = _Voice("backup", fails=1)
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        await _say(adapter, "Hello there.", streamed=streamed)
        with pytest.raises(APIConnectionError):
            await _say(adapter, "How can I help?", streamed=streamed)
        await _say(adapter, "Are you there?", streamed=streamed)
        await _say(adapter, "Good, let's go on.", streamed=streamed)
    finally:
        await adapter.aclose()

    assert first.served == 3
    assert backup.served == 0


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_backup_that_drops_halfway_does_not_bring_the_first_voice_back(
    streamed,
):
    # The first voice fails; the backup speaks half the sentence, then
    # drops. The caller heard the backup, so the call stays on it.
    first = _Voice("first", fails=1)
    backup = _Voice("backup", drop_on=frozenset({1}))
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        await _say(adapter, "Hello there.", streamed=streamed)
        await _say(adapter, "How can I help?", streamed=streamed)
        await _say(adapter, "Are you there?", streamed=streamed)
        # LiveKit marks the voice whose audio played: the hook this relies on.
        assert adapter._serving is backup
    finally:
        await adapter.aclose()

    assert first.calls == 1
    assert backup.calls == 3


@pytest.mark.parametrize("streamed", [False, True])
async def test_the_first_voice_is_the_last_resort_when_every_backup_keeps_failing(
    streamed,
):
    first = _Voice("first", fails=1)
    backup = _Voice("backup", fail_on=frozenset({2, 3}))
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        await _say(adapter, "Hello there.", streamed=streamed)
        for text in ("How can I help?", "Are you there?"):
            with pytest.raises(APIConnectionError):
                await _say(adapter, text, streamed=streamed)
        # The backups failed twice with nothing spoken: the first voice is
        # tried again rather than leaving the caller in silence.
        await _say(adapter, "Can you hear me?", streamed=streamed)
    finally:
        await adapter.aclose()

    assert first.calls == 2
    assert first.served == 1


@pytest.mark.parametrize("streamed", [False, True])
async def test_speech_between_failures_keeps_the_first_voice_out(streamed):
    first = _Voice("first", fails=1)
    # The backup speaks, fails, speaks, then fails once more.
    backup = _Voice("backup", fail_on=frozenset({2, 4}))
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        await _say(adapter, "Hello there.", streamed=streamed)
        with pytest.raises(APIConnectionError):
            await _say(adapter, "How can I help?", streamed=streamed)
        await _say(adapter, "Are you there?", streamed=streamed)
        with pytest.raises(APIConnectionError):
            await _say(adapter, "Can you hear me?", streamed=streamed)
        await _say(adapter, "Good, let's go on.", streamed=streamed)
    finally:
        await adapter.aclose()

    # The backup spoke between its two failures: the first voice stays out.
    assert first.calls == 1
    assert backup.served == 3


@pytest.mark.parametrize("streamed", [False, True])
async def test_livekits_own_run_loop_uses_the_one_way_parts(streamed, monkeypatch):
    # LiveKit's run loop serves the call; only its private recovery hook is
    # replaced. If an upgrade stops calling the hook or moves the status
    # flags, a failed voice would come back mid-call, and this test fails.
    ours = (
        pipeline._OneWaySynthesizeStream if streamed else pipeline._OneWayChunkedStream
    )
    livekit = FallbackSynthesizeStream if streamed else FallbackChunkedStream
    assert ours._run is livekit._run

    hooked: list = []
    hook = ours._try_recovery

    def counted_hook(self, tts):
        hooked.append(tts)
        hook(self, tts)

    monkeypatch.setattr(ours, "_try_recovery", counted_hook)
    overrides: list = []
    override = _CallTTSFallbackAdapter._retry_after_all_failed

    def counted_override(self, event):
        overrides.append(event.available)
        override(self, event)

    monkeypatch.setattr(
        _CallTTSFallbackAdapter, "_retry_after_all_failed", counted_override
    )

    marks: list = []
    mark = _CallTTSFallbackAdapter._active_instance

    def counted_mark(self, tts):
        marks.append(tts)
        mark.fset(self, tts)

    monkeypatch.setattr(
        _CallTTSFallbackAdapter,
        "_active_instance",
        property(mark.fget, counted_mark),
    )

    first = _Voice("first", fails=2)
    backup = _Voice("backup", fails=1)
    adapter = _CallTTSFallbackAdapter([first, backup])
    try:
        stream = adapter.stream() if streamed else adapter.synthesize("Hello there.")
        assert isinstance(stream, ours)
        await stream.aclose()
        with pytest.raises(APIConnectionError):
            await _say(adapter, "Hello there.", streamed=streamed)
        statuses = [
            (s.available, s.recovering_synthesize_task, s.recovering_stream_task)
            for s in adapter._status
        ]
        marks_before_audio = list(marks)
        # The first voice fails again; the backup speaks.
        await _say(adapter, "Are you there?", streamed=streamed)
    finally:
        await adapter.aclose()

    # LiveKit asked to test the failed voices, and the hook started nothing.
    assert {id(tts) for tts in hooked} == {id(first), id(backup)}
    # Each failure reached the override, which turned the voices back on.
    assert overrides == [False, False, False]
    assert statuses == [(True, None, None), (True, None, None)]
    # LiveKit marks the voice whose first audio played: no audio, no mark.
    assert [id(tts) for tts in marks_before_audio] == [id(first)]
    assert [id(tts) for tts in marks[1:]] == [id(backup)]
    assert backup.served == 1


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_workspace_voice_comes_back_and_hails_voices_do_not(streamed):
    # The workspace's own voice and one of Hail's voices each fail once.
    workspace = _Voice("workspace", fails=1)
    hails = _Voice("hails", fails=1)
    last = _Voice("last")
    adapter = _CallTTSFallbackAdapter([workspace, hails, last], recovering=(workspace,))
    try:
        await _say(adapter, "Hello there.", streamed=streamed)
        # LiveKit tested the workspace voice in the background: it is back.
        await _say(adapter, "Are you there?", streamed=streamed)
        hails_status = adapter._status[1]
        hails_recovery = (
            hails_status.recovering_synthesize_task,
            hails_status.recovering_stream_task,
        )
    finally:
        await adapter.aclose()

    assert workspace.served >= 2
    assert last.served == 1
    # Hail's voice was never tested again and stays out.
    assert hails.calls == 1
    assert hails_recovery == (None, None)
    assert hails_status.available is False


def test_a_workspace_key_chain_lets_only_its_own_voice_recover(prod_like):
    org = ResolvedLayer("gemini", "workspace-key", {"voice_id": "Kore"}, True)
    chain = build_tts(org, language="en")
    byo, *house = chain._tts_instances
    assert chain.recovers(byo)
    assert house
    assert not any(chain.recovers(voice) for voice in house)


def test_the_livekit_parts_the_one_way_chain_replaces_still_exist():
    # The one-way chain overrides these private LiveKit parts. If an upgrade
    # renames them, a failed voice would come back mid-call with no error.
    assert callable(getattr(FallbackChunkedStream, "_try_recovery", None))
    assert callable(getattr(FallbackSynthesizeStream, "_try_recovery", None))
    chain = agents_tts.FallbackAdapter([_Voice("a"), _Voice("b")])
    assert len(chain._status) == 2
    assert all(hasattr(status, "available") for status in chain._status)
