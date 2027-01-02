"""Calls that follow the caller into other languages: the agent's
``follow_caller_language`` setting (off by default), which recognizers and
voices can follow, the voice for each reply's text, and the opening."""

from __future__ import annotations

import asyncio
import inspect
import threading
import uuid
from functools import partial
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from hailhq.core.languages import SUPPORTED_LANGUAGES, Language
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import call_languages as langs
from hailhq.voicebot import pipeline
from livekit.agents import Agent as LiveKitAgent
from livekit.agents import stt as agents_stt
from livekit.plugins import cartesia as cartesia_plugin
from livekit.plugins import deepgram as deepgram_plugin
from livekit.plugins import speechmatics as speechmatics_plugin


def _deepgram(model: str = "nova-3") -> deepgram_plugin.STT:
    return deepgram_plugin.STT(api_key="test", model=model, language="en")


def _cartesia() -> cartesia_plugin.TTS:
    return cartesia_plugin.TTS(api_key="test", language="en")


def test_only_nova_3_everywhere_hears_many_languages() -> None:
    assert langs.stt_follows_language(_deepgram())
    assert not langs.stt_follows_language(_deepgram("nova-2"))
    both = agents_stt.FallbackAdapter([_deepgram(), _deepgram()])
    assert langs.stt_follows_language(both)
    mixed = agents_stt.FallbackAdapter(
        [_deepgram(), speechmatics_plugin.STT(api_key="test")]
    )
    assert not langs.stt_follows_language(mixed)
    assert not langs.stt_follows_language(None)


def test_switching_to_many_languages_reaches_every_recognizer() -> None:
    first, second = _deepgram(), _deepgram()
    langs.stt_hear_many(agents_stt.FallbackAdapter([first, second]))
    assert first._opts.language == second._opts.language == langs.MULTI


def test_the_medical_model_does_not_follow() -> None:
    """Nova-3 Medical hears only ten languages in one stream."""
    assert not langs.stt_follows_language(_deepgram("nova-3-medical"))
    assert langs.stt_follows_language(_deepgram("nova-3-general"))


def test_every_language_hail_speaks_can_be_followed() -> None:
    assert langs.usable_languages(["zh", "en", "es", "xx"], "en") == ["zh", "es"]


def test_a_language_no_voice_of_the_call_speaks_is_not_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace's own voice provider without Hail's fallback: only the
    languages that provider speaks (ElevenLabs has no Thai voice in
    Hail's catalogue)."""
    monkeypatch.setattr(pipeline.settings, "cartesia_api_key", "house-cartesia")
    assert "elevenlabs" not in pipeline.tts_providers_for("th")
    own = SimpleNamespace(provider="elevenlabs", fallback_enabled=False, api_key="k")
    speaks = partial(pipeline.org_tts_speaks, own)
    assert langs.usable_languages(["th", "es"], "en", speaks) == ["es"]
    with_fallback = SimpleNamespace(
        provider="elevenlabs", fallback_enabled=True, api_key="k"
    )
    assert langs.usable_languages(
        ["th", "es"], "en", partial(pipeline.org_tts_speaks, with_fallback)
    ) == ["th", "es"]
    assert pipeline.org_tts_speaks(None, "th")
    # A row without its own key picks among Hail's voices, in any language.
    hail_voice = SimpleNamespace(
        provider="elevenlabs", fallback_enabled=False, api_key=None
    )
    assert pipeline.org_tts_speaks(hail_voice, "th")


def test_a_language_hails_own_keys_cannot_speak_is_not_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hail's voices only from the providers it has a key for: with no key
    whose provider speaks Thai, Thai is never offered, with or without a
    workspace voice row."""
    monkeypatch.setattr(pipeline.settings, "cartesia_api_key", "")
    monkeypatch.setattr(pipeline.settings, "eleven_api_key", "house-eleven")
    monkeypatch.setattr(pipeline, "tts_preset_configured", lambda _provider: False)
    assert "elevenlabs" not in pipeline.tts_providers_for("th")
    assert "elevenlabs" in pipeline.tts_providers_for("es")
    hail_voice = SimpleNamespace(
        provider="cartesia", fallback_enabled=False, api_key=None
    )
    with_fallback = SimpleNamespace(
        provider="elevenlabs", fallback_enabled=True, api_key="k"
    )
    for row in (None, hail_voice, with_fallback):
        speaks = partial(pipeline.org_tts_speaks, row)
        assert langs.usable_languages(["th", "es"], "en", speaks) == ["es"]


async def _follow_text(voices: langs.CallVoices, agent: Any, text: str) -> None:
    """Give ``agent`` the voice for a whole reply's language, as the reply
    path does once a reply is read (``reply_language``, ``take``)."""
    _, code = langs.reply_language(
        text, voices.allowed, voices.current, voices.heard, whole=True
    )
    if code is not None:
        await voices.take(agent, code)


class _VoiceAgent:
    def __init__(self) -> None:
        self.voices: list[Any] = []

    def update_options(self, *, tts: Any) -> None:
        self.voices.append(tts)


def test_words_count_in_every_script() -> None:
    assert langs.word_count("Okay") == 1
    assert langs.word_count("Can we do Tuesday") == 4
    assert langs.word_count("我想改一下预约") == 7
    assert langs.word_count("予約を変更したい") == 8
    assert langs.word_count("  ") == 0


async def test_made_voices_close_with_the_call() -> None:
    closed: list[str] = []

    class _Voice:
        def __init__(self, code: str) -> None:
            self.code = code

        async def aclose(self) -> None:
            closed.append(self.code)

    own = _Voice("en")
    voices = langs.CallVoices("en", own, _Voice)  # type: ignore[arg-type]
    voices.follow(["zh"])
    await voices.ready("zh")
    await voices.ready("zh")
    await voices.aclose()
    assert closed == ["zh"]


async def test_a_voice_made_after_the_call_ended_is_closed() -> None:
    """The call ends while a voice is still being made: it is closed when
    it is done, never kept."""
    closed: list[str] = []
    release = threading.Event()

    class _Voice:
        def __init__(self, code: str) -> None:
            release.wait(5)
            self.code = code

        async def aclose(self) -> None:
            closed.append(self.code)

    voices = langs.CallVoices("en", None, _Voice)  # type: ignore[arg-type]
    voices.follow(["zh"])
    voices.prepare("zh")
    making = voices._making["zh"]
    await asyncio.sleep(0)
    await voices.aclose()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await making
    # The thread still finishes the voice; nothing keeps it, and it is
    # closed.
    await asyncio.sleep(0.05)
    assert voices.for_language("zh") is None
    assert closed == ["zh"]


async def test_a_reply_waiting_for_a_voice_keeps_its_voice_when_the_call_ends() -> None:
    """The call ends while a reply waits for a voice being made: the reply
    gets no voice (it keeps the one it has), not an error."""
    release = threading.Event()

    class _Voice:
        def __init__(self, code: str) -> None:
            release.wait(5)
            self.lang = code

        async def aclose(self) -> None:
            return None

    voices = langs.CallVoices("en", None, _Voice)  # type: ignore[arg-type]
    voices.follow(["zh"])
    waiting = asyncio.create_task(voices.ready("zh"))
    await asyncio.sleep(0.01)
    await voices.aclose()
    release.set()
    assert await waiting is None


async def test_a_reply_cancelled_while_waiting_for_a_voice_stays_cancelled() -> None:
    release = threading.Event()

    class _Voice:
        def __init__(self, code: str) -> None:
            release.wait(5)
            self.lang = code

        async def aclose(self) -> None:
            return None

    voices = langs.CallVoices("en", None, _Voice)  # type: ignore[arg-type]
    voices.follow(["zh"])
    waiting = asyncio.create_task(voices.ready("zh"))
    await asyncio.sleep(0.01)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    release.set()
    assert await voices.ready("zh") is not None
    await voices.aclose()


def test_many_languages_keep_numerals() -> None:
    """Deepgram formats numerals in ``multi`` too, in the languages it can:
    an English order number on a call that follows still comes as digits."""
    stt = _deepgram()
    stt.update_options(numerals=False)
    langs.stt_hear_many(stt)
    assert stt._opts.language == langs.MULTI
    assert stt._opts.numerals is True


async def test_no_voice_is_made_once_the_call_ends() -> None:
    made: list[str] = []

    def build(code: str) -> Any:
        made.append(code)
        return SimpleNamespace(lang=code, aclose=_noop)

    voices = langs.CallVoices("en", _cartesia(), build)
    voices.follow(["zh"])
    await voices.aclose()
    assert await voices.ready("zh") is None
    assert made == []


async def _noop() -> None:
    return None


class _Agent(_VoiceAgent):
    def __init__(self) -> None:
        super().__init__()
        self.instructions: list[str] = []
        self.phone_menu: Any = None

    async def update_instructions(self, text: str) -> None:
        self.instructions.append(text)


@pytest.mark.parametrize(
    ("greeting", "told"),
    [
        ("Hola Sam, gracias por llamar. ¿En qué puedo ayudarte?", "es"),
        ("Hallo Sam, danke für Ihren Anruf. Wie kann ich helfen?", "de"),
        ("你好，我是牙科诊所的助理，请问有什么可以帮您？", "zh"),
        ("Hi Sam, thanks for calling. How can I help?", None),
        ("Hi!", None),
        ("", None),
        (None, None),
    ],
)
def test_the_greetings_language_is_told_from_its_text(
    greeting: str | None, told: str | None
) -> None:
    """Told locally, among every language Hail speaks: None for the
    configured language and for a greeting too short to tell."""
    assert langs.greeting_language(greeting, "en") == told


def _two_language_voices(
    made: list[str] | None = None,
) -> tuple[langs.CallVoices, Any]:
    english = _cartesia()

    def build(code: str) -> Any:
        if made is not None:
            made.append(code)
        return SimpleNamespace(lang=code)

    voices = langs.CallVoices("en", english, build)
    voices.follow(["zh"])
    return voices, english


async def test_each_reply_gets_the_voice_for_its_own_language() -> None:
    """Each language gets the voice Hail picks for it, made once; back in
    the configured language, the call's own voice returns."""
    made: list[str] = []
    voices, english = _two_language_voices(made)
    agent = _VoiceAgent()
    await _follow_text(voices, agent, "好的，我可以帮您改一下预约。")
    assert voices.current == "zh" and agent.voices[-1].lang == "zh"
    await _follow_text(voices, agent, "Sure, I can help you change your appointment.")
    assert agent.voices[-1] is english
    await _follow_text(voices, agent, "好的，谢谢您的耐心等待。")
    assert made == ["zh"]


async def test_short_or_unclear_text_keeps_the_voice() -> None:
    """ "OK." or a name could be any language: the voice stays."""
    voices = langs.CallVoices(
        "de", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    voices.follow(["en", "fr"])
    agent = _VoiceAgent()
    await _follow_text(voices, agent, "OK.")
    await _follow_text(voices, agent, "  ")
    assert voices.current == "de" and agent.voices == []


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("da", "Hej, tak fordi du ringede til"),
        ("no", "Hei, takk for at du ringte"),
        ("ms", "Terima kasih kerana menghubungi kami hari"),
        ("sk", "Dobrý deň, ďakujem, že ste nám"),
        ("es", "Claro, déjame revisar eso ahora mismo."),
    ],
)
async def test_a_reply_in_a_close_language_leaves_a_voice_that_does_not_speak_it(
    code: str, text: str
) -> None:
    """Any language allowed: close languages share the likelihood, yet a
    reply's first words in one of them never stay in the English voice."""
    voices = langs.CallVoices("en", _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow([c for c in get_args(Language) if c != "en"])
    agent = _VoiceAgent()
    await _follow_text(voices, agent, text)
    assert voices.current == code


@pytest.mark.parametrize(
    "text",
    ["Mm-hmm.", "Dr. Smith, Acme Dental, 123 Main", "OK, María."],
)
async def test_short_text_or_names_keep_the_voice_with_any_language(text: str) -> None:
    voices = langs.CallVoices("es", _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow([c for c in get_args(Language) if c != "es"])
    agent = _VoiceAgent()
    await _follow_text(voices, agent, text)
    assert voices.current == "es" and agent.voices == []


@pytest.mark.parametrize(
    ("current", "text"),
    [
        ("en", "Perfect, Hans Müller at Bahnhofstraße 12, right?"),
        ("de", "OK, José García, 555 0100, got it."),
    ],
)
async def test_a_line_around_a_foreign_name_keeps_the_voice_with_any_language(
    current: str, text: str
) -> None:
    """An English line with a German name and street (or a Spanish name)
    leans to that language without being in it: no voice of a third
    language takes it."""
    voices = langs.CallVoices(current, _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow([c for c in get_args(Language) if c != current])
    agent = _VoiceAgent()
    await _follow_text(voices, agent, text)
    assert voices.current == current and agent.voices == []


async def test_a_call_back_in_one_language_keeps_its_voice_for_the_opening() -> None:
    """The opening chose Chinese, then recognition refused the switch
    (``follow(())``): asking for the opening's language again keeps the
    call's own voice."""
    own = _cartesia()
    voices = langs.CallVoices("en", own, lambda c: SimpleNamespace(lang=c))
    agent = _VoiceAgent()
    voices.follow(["zh"], "zh")
    opening = langs.OpeningLanguage(voices, agent)
    await opening.ready()
    assert opening.now() == "zh"
    voices.follow(())
    voices.use(agent, "en")
    opening.fitted(lambda: "fitted")
    assert voices.current == "en" and agent.voices[-1] is own


@pytest.mark.parametrize("greeting", ["es", None])
async def test_a_voicemail_says_the_ai_line_in_the_openings_language(
    greeting: str | None,
) -> None:
    """An English agent whose greeting is in Spanish: the AI line on a
    voicemail is the Spanish one, in the Spanish voice, as a person who
    answered would hear it. Without such a greeting it stays English."""
    voices = langs.CallVoices("en", _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow(["es"], greeting)
    agent = _VoiceAgent()
    opening = langs.OpeningLanguage(voices, agent)
    metadata = {"org_name": "Northgate Dental", "direction": "outbound"}
    line = await agent_mod.voicemail_notice(metadata, opening)
    spoken = greeting or "en"
    assert line == agent_mod.disclosure_line(
        "Northgate Dental", "outbound", None, spoken
    )
    assert line != agent_mod.disclosure_line(
        "Northgate Dental", "outbound", None, "es" if spoken == "en" else "en"
    )
    assert voices.current == spoken
    # The same choice the live opening makes: never a second one.
    assert opening.now() == spoken
    # The call changed language after its opening (the person asked for
    # it): the line follows, and the voice is not set back to the opening's.
    later = "es" if spoken == "en" else "en"
    await voices.ready(later)
    assert voices.use(agent, later)
    switched = await agent_mod.voicemail_notice(metadata, opening)
    assert switched == agent_mod.disclosure_line(
        "Northgate Dental", "outbound", None, later
    )
    assert voices.current == later
    voices.use(agent, spoken)
    # Opted out of the AI line: nothing to say.
    no_line = {**metadata, "ai_disclosure": False}
    assert await agent_mod.voicemail_notice(no_line, opening) is None
    # The call's voicemail handle takes its line from the opening's language.
    source = inspect.getsource(agent_mod._run_call)
    assert "notice=lambda: voicemail_notice(metadata, opening_language)" in source


async def test_a_one_language_call_never_changes_the_voice() -> None:
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    agent = _VoiceAgent()
    await _follow_text(voices, agent, "好的，我可以帮您改一下预约。")
    assert voices.current == "en" and agent.voices == []


async def test_a_language_without_a_voice_keeps_the_voice() -> None:
    """A workspace's own voice that cannot speak the language, with no Hail
    fallback: the build refuses, and the voice stays as it is."""

    def build(code: str) -> Any:
        raise RuntimeError(f"no voice for {code}")

    voices = langs.CallVoices("en", _cartesia(), build)
    voices.follow(["zh"])
    agent = _VoiceAgent()
    await _follow_text(voices, agent, "好的，我可以帮您改一下预约。")
    assert voices.current == "en" and agent.voices == []


async def _spoken_with(agent: Any, monkeypatch: pytest.MonkeyPatch, text: str) -> Any:
    """Run ``text`` through the agent's real ``tts_node`` and return the
    voice LiveKit's node would read when it starts."""

    seen: list[Any] = []
    heard: list[str] = []

    async def node(agent_: Any, chunks: Any, _settings: Any) -> Any:
        seen.append(agent_.tts)
        async for chunk in chunks:
            heard.append(chunk)
        yield "frame"

    monkeypatch.setattr(LiveKitAgent.default, "tts_node", staticmethod(node))

    async def stream() -> Any:
        for word in text.split(" "):
            yield word + " "

    frames = await agent.tts_node(stream(), None)
    assert [f async for f in frames] == ["frame"]
    # Every word reaches the voice, in order.
    assert "".join(heard).split() == text.split()
    return seen[0]


async def test_a_one_language_reply_goes_straight_to_the_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    english = _cartesia()
    agent = agent_mod.SpeechSanitizingAgent(instructions="test", tts=english)
    agent.call_voices = langs.CallVoices(
        "en", english, lambda code: SimpleNamespace(lang=code)
    )
    voice = await _spoken_with(agent, monkeypatch, "好的，我可以帮您改一下预约。")
    assert voice is english


async def test_an_opening_back_in_one_language_is_built_in_it() -> None:
    """The opening's language was chosen, then the call went back to its
    one language (a failed switch): the rest of the opening is built in the
    configured language, never in one its voice does not speak."""
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    agent = _VoiceAgent()
    voices.follow(["es"], "es")
    opening = langs.OpeningLanguage(voices, agent)
    await opening.ready()
    assert opening.now() == "es"
    voices.follow(())
    voices.use(agent, "en")
    assert opening.now() == "en"
    assert await opening.ahead() == "en"
    assert opening.fitted(lambda: "fitted") is not None
    assert voices.current == "en"


async def test_an_opening_whose_voice_cannot_change_is_built_in_the_configured_language() -> (
    None
):
    """The greeting opens in Spanish, but the agent refused the Spanish voice: the
    opening is built in the configured language, the one its voice speaks."""

    class _Refusing(_VoiceAgent):
        def update_options(self, *, tts: Any) -> None:
            raise RuntimeError("voice refused")

    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    voices.follow(["es"], "es")
    opening = langs.OpeningLanguage(voices, _Refusing())
    await opening.ready()
    assert opening.now() == "en"
    assert await opening.ahead() == "en"
    assert voices.current == "en"
    assert opening.fitted(lambda: "fitted") is not None


_EVERY_LANGUAGE = sorted(langs.SUPPORTED_LANGUAGES)


@pytest.mark.parametrize(
    ("current", "text", "language"),
    [
        # Names, streets and places in an English line keep the voice.
        ("en", "Perfect, Søren Jørgensen at Nørrebrogade 12, right?", None),
        ("en", "OK, Bjørn Håkonsen, Storgata 5, Tromsø, correct?", None),
        ("en", "Sure, Đorđe Petrović at Knez Mihailova, Beograd.", None),
        ("en", "Perfect, Hans Müller at Bahnhofstraße 12, right?", None),
        # A sentence in another language takes its voice, close ones too.
        ("en", "Hej, tak fordi du ringede til os i dag.", "da"),
        ("en", "Hei, takk for at du ringte oss i dag.", "no"),
        ("en", "Gerne, wann passt es Ihnen am besten?", "de"),
        ("en", "Claro, déjame revisar eso ahora mismo.", "es"),
        ("en", "Dobre, hneď skontrolujem vašu rezerváciu.", "sk"),
        ("es", "Sure, I can move your booking to Tuesday at ten.", "en"),
        # German nouns and the polite Sie are capitalized too.
        ("en", "Gerne, Ihr Termin ist bestätigt.", "de"),
        ("en", "Danke, Ihre Nachricht an Frau Becker ist notiert.", "de"),
        ("es", "Yes, I can do that.", "en"),
        # Japanese that starts with kanji is told from its whole sentence.
        ("zh", "東京都新宿区西新宿二丁目です。", "ja"),
        ("zh", "山田様、予約を確認しました。", "ja"),
    ],
)
def test_a_reply_is_told_by_its_words_not_its_names(
    current: str, text: str, language: str | None
) -> None:
    assert langs.text_language(text, _EVERY_LANGUAGE, current) == language


def test_the_voice_waits_for_the_first_sentence() -> None:
    """A reply's language is told from its first sentence, not a few
    characters of it (kanji are shared by Chinese and Japanese)."""
    assert not langs.enough_to_tell("東京都新宿区")
    assert not langs.enough_to_tell("Sure, I can help you")
    assert langs.enough_to_tell("東京都新宿区西新宿二丁目です。予約")
    assert langs.enough_to_tell("Sure, I can help you with that today. What")
    assert langs.enough_to_tell(" ".join(["word"] * langs.TEXT_LANGUAGE_MAX_WORDS))


def test_the_voice_waits_past_the_names_of_a_first_sentence() -> None:
    """A first sentence made mostly of names is not enough to tell: the voice
    waits for words ``text_language`` keeps, then follows them."""
    words = [
        "Perfecto,",
        "Sam",
        "Lee",
        "en",
        "Northgate",
        "Avenue.",
        "Le",
        "confirmo",
        "la",
        "cita",
        "para",
        "el",
        "martes.",
    ]
    assert not langs.enough_to_tell(" ".join(words[:7]))
    head = next(
        " ".join(words[:n])
        for n in range(1, len(words) + 1)
        if langs.enough_to_tell(" ".join(words[:n]))
    )
    assert langs.text_language(head, ("en", "es"), "en") == "es"


# The setting: off by default, on follows the caller into other languages.


def _session(stt: Any = None) -> Any:
    return SimpleNamespace(stt=stt or _deepgram(), tts=_cartesia())


def _follow(
    metadata: dict[str, Any],
    stt: Any = None,
    speaks: Any = lambda _code: True,
    voices: Any = None,
) -> tuple[tuple[str, ...], langs.CallVoices, Any]:
    session = _session(stt)
    voices = voices or langs.CallVoices(
        "en", session.tts, lambda code: SimpleNamespace(lang=code)
    )
    # On unless the test says otherwise: most tests here are about how a call
    # that follows behaves.
    metadata = {"follow_caller_language": True, **metadata}
    also = agent_mod.follow_caller_language(
        session, uuid.uuid4(), metadata, voices, speaks
    )
    return also, voices, session.stt


_OTHERS = tuple(c for c in SUPPORTED_LANGUAGES if c != "en")


@pytest.mark.parametrize(
    "metadata",
    [
        {"follow_caller_language": True},
        # A call on the workspace's own model follows too: nothing reads its
        # instructions.
        {"follow_caller_language": True, "llm": {"base_url": "https://x"}},
    ],
)
def test_a_call_with_the_setting_on_follows_the_caller(
    metadata: dict[str, Any],
) -> None:
    """On, whatever the instructions say: every language a voice of the
    call speaks, with recognition on ``multi`` before the session starts."""
    also, voices, stt = _follow({"system_prompt": "Be kind.", **metadata})
    assert also == _OTHERS
    assert voices.allowed == ("en", *_OTHERS)
    assert stt._opts.language == langs.MULTI


@pytest.mark.parametrize("value", [False, None, "true", 1])
def test_the_setting_off_keeps_the_call_in_its_language(value: Any) -> None:
    """Off, missing or anything but true: recognition, voice and greeting
    stay in the configured language. Recognition in one language hears it
    better than one listening for every language."""
    metadata: dict[str, Any] = {
        "first_message": "Hola Sam, gracias por llamar. ¿En qué puedo ayudarte?"
    }
    session = _session()
    voices = langs.CallVoices(
        "en", session.tts, lambda code: SimpleNamespace(lang=code)
    )
    if value is not None:
        metadata["follow_caller_language"] = value
    also = agent_mod.follow_caller_language(
        session, uuid.uuid4(), metadata, voices, lambda _code: True
    )
    stt = session.stt
    assert also == ()
    assert voices.allowed == ("en",) and voices.opening is None
    assert stt._opts.language == "en"


def test_a_language_no_voice_speaks_is_never_followed() -> None:
    also, voices, _stt = _follow({}, speaks=lambda code: code != "th")
    assert "th" not in also and "th" not in voices.allowed
    assert "es" in also


@pytest.mark.parametrize(
    "stt",
    [
        _deepgram("nova-2"),
        _deepgram("nova-3-medical"),
        speechmatics_plugin.STT(api_key="test"),
        None,
    ],
)
def test_recognition_that_cannot_hear_many_languages_keeps_one(stt: Any) -> None:
    session = SimpleNamespace(stt=stt, tts=_cartesia())
    voices = langs.CallVoices("en", session.tts, lambda c: SimpleNamespace(lang=c))
    also = agent_mod.follow_caller_language(
        session,
        uuid.uuid4(),
        {"follow_caller_language": True},
        voices,
        lambda _code: True,
    )
    assert also == () and voices.allowed == ("en",)


def test_recognition_that_refuses_the_switch_keeps_one_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt = _deepgram()

    def _refuse(**_kwargs: Any) -> None:
        raise RuntimeError("stream refused")

    monkeypatch.setattr(stt, "update_options", _refuse)
    also, voices, _stt = _follow({}, stt=stt)
    assert also == () and voices.allowed == ("en",)


async def test_a_greeting_in_another_language_opens_the_call_in_it() -> None:
    also, voices, _stt = _follow(
        {"first_message": "Hola Sam, gracias por llamar. ¿En qué puedo ayudarte?"}
    )
    assert "es" in also and voices.opening == "es"
    assert "Start in Spanish, unless" in agent_mod.build_instructions(
        "Be kind.", language="en", also=also, start=voices.opening
    )
    agent = _VoiceAgent()
    opening = langs.OpeningLanguage(voices, agent)
    # Lines made ahead (during answering machine detection) are made in the
    # greeting's voice, made off the loop; the language is fixed when said.
    assert await opening.ahead() == "es" and agent.voices[-1].lang == "es"
    assert not voices.opening_fixed
    await opening.ready()
    assert opening.now() == "es" and agent.voices[-1].lang == "es"
    # The greeting fitted to the configured language's AI notice is unused.
    assert opening.fitted(lambda: "fitted") is None


def test_a_greeting_in_the_configured_language_opens_in_it() -> None:
    _also, voices, _stt = _follow(
        {"first_message": "Hi Sam, thanks for calling. How can I help?"}
    )
    assert voices.opening is None
    opening = langs.OpeningLanguage(voices, _VoiceAgent())
    assert opening.now() == "en"

    def fitted() -> str:
        return "fitted"

    assert opening.fitted(fitted) is fitted


def test_a_custom_ai_notice_keeps_the_configured_opening() -> None:
    """A custom AI notice is said as written: the opening stays in the
    configured language, and the call still follows the caller."""
    also, voices, _stt = _follow(
        {
            "first_message": "Hola Sam, gracias por llamar. ¿En qué puedo ayudarte?",
            "ai_disclosure_line": "You are speaking with an AI assistant.",
        }
    )
    assert "es" in also and voices.opening is None
    assert langs.OpeningLanguage(voices, _VoiceAgent()).now() == "en"


def test_the_call_sets_its_languages_before_the_agent_and_the_session() -> None:
    """In the call setup the languages are known before the agent's
    instructions are built and before recognition opens its stream."""
    source = inspect.getsource(agent_mod._run_call)
    followed = source.index("follow_caller_language(")
    built = source.index("instructions=instructions_for(also)")
    started = source.index("await session.start(")
    opened = source.index("opening_language.now()")
    assert followed < built < started < opened


async def test_a_voice_that_fails_mid_call_takes_its_language_out_of_the_prompt() -> (
    None
):
    """The Spanish voice cannot be made when a reply needs it. The reply
    keeps the voice that speaks, and the instructions stop naming Spanish,
    so later replies match a voice."""

    def build(code: str) -> Any:
        if code == "es":
            raise pipeline.ProviderKeyError("no voice")
        return SimpleNamespace(lang=code)

    voices = langs.CallVoices("en", _cartesia(), build)
    also, voices, _stt = _follow({}, voices=voices)
    agent = _Agent()

    async def name_again(left: Any) -> None:
        await agent.update_instructions(f"languages: {list(left)}")

    voices.on_drop = name_again
    await _follow_text(
        voices, agent, "Claro, su pedido llegó ayer por la tarde a la tienda."
    )
    await asyncio.sleep(0)
    assert voices.current == "en" and agent.voices == []
    assert "es" not in voices.allowed and "de" in voices.allowed
    assert agent.instructions == [f"languages: {[c for c in also if c != 'es']}"]
    # A later follow never gives the call Spanish back.
    voices.follow(also)
    assert "es" not in voices.allowed


async def test_an_english_reply_gets_the_english_voice_whatever_the_caller_spoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller spoke Hindi; the agent answers in English: the reply is
    read and spoken by the English voice. And a reply in Chinese gets the
    Chinese voice."""
    english = _cartesia()
    voices = langs.CallVoices("en", english, lambda code: SimpleNamespace(lang=code))
    _follow({}, voices=voices)
    agent = agent_mod.SpeechSanitizingAgent(instructions="test", tts=english)
    agent.call_voices = voices
    voices.hear("hi")
    assert voices.switching()
    voice = await _spoken_with(
        agent, monkeypatch, "Sure, I can move your booking to Tuesday at ten."
    )
    assert voice is english
    voice = await _spoken_with(
        agent, monkeypatch, "好的，我可以把您的预约改到星期二上午十点。"
    )
    assert voice.lang == "zh"


@pytest.mark.parametrize(
    ("configured", "reply"),
    [
        ("en", "Sure."),
        ("en", "Okay, one moment please."),
        ("en", "Got it, thanks."),
        ("en", "Yes, that works for me."),
        ("en", "Great, you're all set for Tuesday at 3 PM."),
        ("en", "Let me check that for you."),
        ("en", "Thanks for calling Northgate Dental, this is the front desk."),
        ("en", "Could you spell your last name for me, please?"),
        ("en", "Perfect. Is there anything else I can help you with today?"),
        ("en", "No problem at all, have a great day!"),
        ("de", "Alles klar, einen Moment bitte."),
        ("de", "Gerne, ich schaue kurz nach."),
        ("fr", "D'accord, un instant s'il vous plaît."),
        ("es", "Perfecto, un momento por favor."),
    ],
)
async def test_everyday_replies_keep_the_calls_voice_with_every_language(
    monkeypatch: pytest.MonkeyPatch, configured: str, reply: str
) -> None:
    """With the setting on, a call allows every language Hail speaks: an
    everyday reply in the call's own language never moves the voice."""
    own = _cartesia()
    voices = langs.CallVoices(configured, own, lambda code: SimpleNamespace(lang=code))
    voices.follow([c for c in SUPPORTED_LANGUAGES if c != configured])
    agent = agent_mod.SpeechSanitizingAgent(instructions="test", tts=own)
    agent.call_voices = voices
    assert await _spoken_with(agent, monkeypatch, reply) is own
    assert voices.current == configured


async def _started_after(
    agent: Any, monkeypatch: pytest.MonkeyPatch, reply: str
) -> tuple[int, Any]:
    """Stream ``reply`` word by word through the agent's real ``tts_node``:
    how many words the model had given when the first one reached the voice,
    and that voice."""
    words = reply.split(" ")
    given: list[str] = []
    started: list[tuple[int, Any]] = []

    async def node(agent_: Any, chunks: Any, _settings: Any) -> Any:
        async for _chunk in chunks:
            if not started:
                started.append((len(given), agent_.tts))
        yield "frame"

    monkeypatch.setattr(LiveKitAgent.default, "tts_node", staticmethod(node))

    async def stream() -> Any:
        for word in words:
            given.append(word)
            yield word + " "

    frames = await agent.tts_node(stream(), None)
    assert [f async for f in frames] == ["frame"]
    return started[0]


def _following(configured: str) -> tuple[Any, langs.CallVoices, Any]:
    own = _cartesia()
    voices = langs.CallVoices(configured, own, lambda code: SimpleNamespace(lang=code))
    voices.follow([c for c in SUPPORTED_LANGUAGES if c != configured])
    agent = agent_mod.SpeechSanitizingAgent(instructions="test", tts=own)
    agent.call_voices = voices
    return agent, voices, own


@pytest.mark.parametrize("heard", [None, "multi", "en-US", "en", "xx"])
@pytest.mark.parametrize(
    "reply",
    [
        "Got it. Let me check the calendar for Tuesday.",
        "Sure. Let me check that for you.",
        "Okay.",
    ],
)
async def test_a_reply_while_the_caller_speaks_the_voices_language_is_not_held(
    monkeypatch: pytest.MonkeyPatch, heard: str | None, reply: str
) -> None:
    """While recognition last heard the voice's language, or did not say
    (or heard one the call does not speak), each reply goes to the voice
    with its first word, as on a call in one language."""
    agent, voices, own = _following("en")
    voices.hear(heard)
    assert not voices.switching()
    assert await _started_after(agent, monkeypatch, reply) == (1, own)


async def test_a_reply_after_the_caller_switched_is_read_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller spoke Spanish: the reply is read before it is spoken, and
    takes the Spanish voice as soon as its first words are surely Spanish,
    not after its first sentence."""
    agent, voices, own = _following("en")
    voices.hear("es-419")
    assert voices.heard == "es" and voices.switching()
    assert agent.tts is own
    reply = (
        "Por supuesto, ahora mismo reviso su cita del martes. Un momento, por favor."
    )
    started, voice = await _started_after(agent, monkeypatch, reply)
    assert voice.lang == "es" and voices.current == "es"
    words = reply.split(" ")
    sure = next(
        n
        for n in range(1, len(words) + 1)
        if langs.text_language(" ".join(words[:n]) + " ", voices.allowed, "en") == "es"
    )
    held_until = next(
        n
        for n in range(1, len(words) + 1)
        if langs.enough_to_tell(" ".join(words[:n]) + " ")
    )
    assert started == sure < held_until
    # Spanish heard again, the voice speaks it: the next reply is not held.
    voices.hear("es")
    assert not voices.switching()
    assert await _started_after(agent, monkeypatch, "Perfecto, gracias.") == (
        1,
        voice,
    )


async def test_a_reply_not_sure_at_the_limit_takes_the_callers_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller spoke Spanish and the reply's start is still not sure
    among every language at the hold limit (Spanish shares it with close
    languages): it takes the Spanish voice, the language the caller spoke,
    not the old voice."""
    agent, voices, _own = _following("en")
    voices.hear("es")
    reply = "Claro, déjeme revisar su cita del martes. Un momento, por favor."
    words = reply.split(" ")
    held_until = next(
        n
        for n in range(1, len(words) + 1)
        if langs.enough_to_tell(" ".join(words[:n]) + " ")
    )
    start = " ".join(words[:held_until]) + " "
    assert langs.text_language(start, voices.allowed, "en") is None
    started, voice = await _started_after(agent, monkeypatch, reply)
    assert started == held_until
    assert voice.lang == "es" and voices.current == "es"


@pytest.mark.parametrize(
    "reply",
    [
        "Got it. Let me check the calendar for Tuesday.",
        "Sure, I can move your booking to Tuesday at ten.",
    ],
)
async def test_an_unsure_reply_in_the_voices_language_keeps_its_voice(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    """The caller spoke Spanish but the agent answers in English: a start
    not sure among every language still reads as English against Spanish,
    so the English voice says it."""
    agent, voices, own = _following("en")
    voices.hear("es")
    _started, voice = await _started_after(agent, monkeypatch, reply)
    assert voice is own and voices.current == "en"


def test_an_unsure_reply_keeps_the_voice_when_the_call_cannot_speak_the_callers() -> (
    None
):
    """At the limit with no sure read, a language the call does not speak
    (or none heard) keeps the voice."""
    start = "Claro, déjeme revisar su cita del martes. Un "
    allowed = ("en", *[c for c in SUPPORTED_LANGUAGES if c not in ("en", "es")])
    assert langs.reply_language(start, allowed, "en", "es") == (True, None)
    assert langs.reply_language(start, allowed, "en", None) == (True, None)


async def test_the_voice_of_a_heard_language_is_made_off_the_loop() -> None:
    """Hearing another language starts making its voice in a thread, so no
    call on the worker waits for it, and opens its connection."""
    threads: list[int] = []
    warmed: list[str] = []

    class _Voice:
        def __init__(self, code: str) -> None:
            threads.append(threading.get_ident())
            self.lang = code

        def prewarm(self) -> None:
            warmed.append(self.lang)

        async def aclose(self) -> None:
            return None

    voices = langs.CallVoices("en", _cartesia(), _Voice)  # type: ignore[arg-type]
    voices.follow(["es", "de"])
    voices.hear("es")
    voices.hear("es")
    voices.hear("en")
    assert await voices.ready("es") is not None
    assert threads and threading.get_ident() not in threads
    assert warmed == ["es"] and len(threads) == 1
    await voices.aclose()


async def test_a_voice_not_made_yet_keeps_the_language() -> None:
    """A voice still being made is not a voice that failed: the language
    stays allowed, and the reply keeps the voice it has."""
    voices, _english = _two_language_voices()
    agent = _VoiceAgent()
    assert not voices.use(agent, "zh")
    assert "zh" in voices.allowed and voices.current == "en"
    assert await voices.take(agent, "zh")
    assert voices.current == "zh"
    await voices.aclose()


@pytest.mark.parametrize("code", sorted(SUPPORTED_LANGUAGES))
def test_every_hail_language_is_heard_as_itself(code: str) -> None:
    assert langs.heard_language(code) == code


@pytest.mark.parametrize(
    ("reported", "code"),
    [
        ("es-419", "es"),
        ("zh-CN", "zh"),
        ("zh-HK", "zh"),
        ("pt-BR", "pt"),
        ("nl-BE", "nl"),
        ("en-US", "en"),
        ("multi", None),
        ("", None),
        (None, None),
        ("sw", None),
    ],
)
def test_the_heard_language_is_hails_code(
    reported: str | None, code: str | None
) -> None:
    assert langs.heard_language(reported) == code


async def test_a_reply_is_spoken_whole_when_its_language_cannot_be_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telling the language fails: the voice stays and every word is still
    spoken."""
    agent, voices, own = _following("en")
    voices.hear("es")

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("model missing")

    monkeypatch.setattr(agent_mod, "reply_language", broken)
    reply = "Claro, déjeme revisar su cita del martes."
    assert await _spoken_with(agent, monkeypatch, reply) is own
    assert voices.current == "en"


def test_final_transcripts_give_the_heard_language() -> None:
    """Only final transcripts with words count: a partial one or silence
    does not move what was heard."""
    handlers: dict[str, Any] = {}

    class _Session:
        def on(self, name: str) -> Any:
            def register(fn: Any) -> Any:
                handlers[name] = fn
                return fn

            return register

    voices = langs.CallVoices("en", _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow(["es"])
    agent_mod.follow_heard_language(_Session(), voices)  # type: ignore[arg-type]
    hear = handlers["user_input_transcribed"]
    hear(SimpleNamespace(is_final=False, transcript="Hola", language="es"))
    assert voices.heard is None
    hear(SimpleNamespace(is_final=True, transcript="", language="es"))
    assert voices.heard is None
    hear(SimpleNamespace(is_final=True, transcript="Hola, buenas.", language="es"))
    assert voices.heard == "es"
