"""Calls whose instructions allow more than one language: the read of the
instructions, which recognizers and voices can follow, and the switch."""

from __future__ import annotations

import asyncio
import inspect
import json
import uuid
from functools import partial
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from hailhq.core.db import session_scope
from hailhq.core.languages import Language
from hailhq.core.models import CallLanguageRead
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import call_languages as langs
from hailhq.voicebot import pipeline
from livekit.agents import stt as agents_stt
from livekit.plugins import cartesia as cartesia_plugin
from livekit.plugins import deepgram as deepgram_plugin
from livekit.plugins import elevenlabs as elevenlabs_plugin
from livekit.plugins import speechmatics as speechmatics_plugin
from sqlalchemy import func, update

from ._fakes import ScriptedLLM


def _deepgram(model: str = "nova-3") -> deepgram_plugin.STT:
    return deepgram_plugin.STT(api_key="test", model=model, language="en")


def _cartesia() -> cartesia_plugin.TTS:
    return cartesia_plugin.TTS(api_key="test", language="en")


def _elevenlabs() -> elevenlabs_plugin.TTS:
    return elevenlabs_plugin.TTS(api_key="test", voice_id="test")


async def test_the_read_keeps_known_languages_in_order() -> None:
    llm = ScriptedLLM([("tool", "save_languages", '{"languages": ["zh", "en", "zz"]}')])
    assert await langs.read_languages(llm, "Answer in Chinese.") == ["zh", "en"]
    assert llm.calls[0]["tool_choice"] == "required"


async def test_any_language_means_every_language_hail_speaks() -> None:
    llm = ScriptedLLM(
        [("tool", "save_languages", '{"languages": ["fr"], "any_language": true}')]
    )
    codes = await langs.read_languages(llm, "Reply in the caller's language.")
    assert codes is not None and codes[0] == "fr"
    assert {"en", "zh", "es", "de"} <= set(codes)


async def test_no_saved_language_is_none() -> None:
    llm = ScriptedLLM([("text", "English.")])
    assert await langs.read_languages(llm, "Be kind.") is None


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
    voices.for_language("zh")
    voices.for_language("zh")
    await voices.aclose()
    assert closed == ["zh"]


class _Session:
    def __init__(self, stt: Any, tts: Any) -> None:
        self.stt = stt
        self.tts = tts
        self.agent_state = "initializing"
        self.user_state = "listening"
        self.handlers: dict[str, Any] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    def off(self, event: str, handler: Any) -> None:
        if self.handlers.get(event) == handler:
            del self.handlers[event]


async def test_nothing_to_read_reads_nothing() -> None:
    llm = ScriptedLLM([("tool", "save_languages", '{"languages": ["en"]}')])
    assert await langs.read_languages(llm, "  ") is None
    assert llm.calls == []


async def test_recognition_switches_only_when_no_words_are_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reconnect drops a sentence in progress and the final still owed for
    one just ended: switch before the session runs, or once the person is
    not speaking and their last sentence has its final."""
    session = _Session(_deepgram(), _cartesia())
    watch = langs.SpeechWatch(session)
    session.agent_state = "initializing"
    await asyncio.wait_for(langs.when_quiet(watch), 1)
    # Nobody spoke yet: no final is owed.
    session.agent_state = "listening"
    await asyncio.wait_for(langs.when_quiet(watch), 1)
    # The person speaks, then stops: the final is still owed.
    session.user_state = "speaking"
    session.handlers["user_state_changed"](SimpleNamespace(new_state="speaking"))
    waiting = asyncio.create_task(langs.when_quiet(watch))
    await asyncio.sleep(0)
    session.user_state = "listening"
    session.handlers["user_state_changed"](SimpleNamespace(new_state="listening"))
    await asyncio.sleep(0)
    assert not waiting.done()
    # A partial does not settle it; the final does.
    session.handlers["user_input_transcribed"](SimpleNamespace(is_final=False))
    await asyncio.sleep(0)
    assert not waiting.done()
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=True, transcript="I need to change")
    )
    await asyncio.wait_for(waiting, 1)
    # One sentence, two finals: words after the first final owe a second.
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=False, transcript="my booking")
    )
    waiting = asyncio.create_task(langs.when_quiet(watch))
    await asyncio.sleep(0)
    assert not waiting.done()
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=True, transcript="my booking")
    )
    await asyncio.wait_for(waiting, 1)
    # Bounded: a final that never comes does not hold it forever.
    session.handlers["user_state_changed"](SimpleNamespace(new_state="speaking"))
    monkeypatch.setattr(langs, "QUIET_WAIT_SECONDS", 0.01)
    await asyncio.wait_for(langs.when_quiet(watch), 1)
    watch.close()
    assert "user_state_changed" not in session.handlers


def test_many_languages_without_numerals() -> None:
    stt = _deepgram()
    stt.update_options(numerals=True)
    langs.stt_hear_many(stt)
    assert stt._opts.language == langs.MULTI
    assert stt._opts.numerals is False


async def test_no_voice_is_made_once_the_call_ends() -> None:
    made: list[str] = []

    def build(code: str) -> Any:
        made.append(code)
        return SimpleNamespace(lang=code, aclose=_noop)

    voices = langs.CallVoices("en", _cartesia(), build)
    await voices.aclose()
    assert voices.for_language("zh") is None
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


async def _follow(
    monkeypatch,
    session: _Session,
    saved: str,
    speaks: Any = lambda _code: True,
    voices: Any = None,
) -> _Agent:
    monkeypatch.setattr(
        agent_mod,
        "house_classifier",
        lambda: (ScriptedLLM([("tool", "save_languages", saved)]), []),
    )
    agent = _Agent()
    await agent_mod.follow_call_languages(
        session,  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        {"system_prompt": "Answer in Chinese; English when the caller speaks it."},
        "en",
        lambda also: f"languages: {list(also)}",
        voices
        or langs.CallVoices("en", session.tts, lambda code: SimpleNamespace(lang=code)),
        speaks,
    )
    return agent


async def test_instructions_in_the_configured_language_keep_its_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = await _follow(
        monkeypatch, _Session(_deepgram(), _cartesia()), '{"languages": ["en", "zh"]}'
    )
    assert agent.voices == []
    assert agent.instructions == ["languages: ['zh']"]


async def test_a_language_no_voice_speaks_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt = _deepgram()
    agent = await _follow(
        monkeypatch,
        _Session(stt, _cartesia()),
        '{"languages": ["th", "en"]}',
        speaks=lambda code: code != "th",
    )
    assert stt._opts.language == "en"
    assert agent.voices == []
    assert agent.instructions == []


async def test_a_one_language_call_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt = _deepgram()
    agent = await _follow(
        monkeypatch, _Session(stt, _cartesia()), '{"languages": ["en"]}'
    )
    assert stt._opts.language == "en"
    assert agent.instructions == []


async def test_a_failed_read_keeps_the_configured_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt = _deepgram()

    class _Broken(ScriptedLLM):
        def chat(self, **kwargs: Any) -> Any:
            raise RuntimeError("provider down")

    monkeypatch.setattr(agent_mod, "house_classifier", lambda: (_Broken([]), []))
    agent = _Agent()
    await agent_mod.follow_call_languages(
        _Session(stt, _cartesia()),  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        {"system_prompt": "Answer in Chinese."},
        "en",
        lambda also: "x",
        langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code)),
    )
    assert stt._opts.language == "en"
    assert agent.instructions == []


async def test_each_house_model_reads_in_turn_outside_the_amd_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read asks each house model itself, not the classifier failover
    (which caps every try at AMD's few seconds): one that fails hands the
    read to the next."""
    stt = _deepgram()

    class _Broken(ScriptedLLM):
        def chat(self, **kwargs: Any) -> Any:
            raise RuntimeError("provider down")

    class _Failover(ScriptedLLM):
        def chat(self, **kwargs: Any) -> Any:
            raise AssertionError("the read went through the AMD failover")

    backup = ScriptedLLM([("tool", "save_languages", '{"languages": ["en", "zh"]}')])
    monkeypatch.setattr(
        agent_mod,
        "house_classifier",
        lambda: (_Failover([]), [_Broken([]), backup]),
    )
    agent = _Agent()
    await agent_mod.follow_call_languages(
        _Session(stt, _cartesia()),  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        {"system_prompt": "Answer in Chinese."},
        "en",
        lambda also: f"languages: {list(also)}",
        langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code)),
    )
    assert agent.instructions == ["languages: ['zh']"]


async def test_a_house_model_that_saves_nothing_hands_the_read_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A house model that answers without saving (no tool call) gave no
    answer: the next house model reads the setup."""
    stt = _deepgram()
    silent = ScriptedLLM([("text", "Chinese and English.")])
    backup = ScriptedLLM([("tool", "save_languages", '{"languages": ["en", "zh"]}')])
    monkeypatch.setattr(
        agent_mod, "house_classifier", lambda: (backup, [silent, backup])
    )
    agent = _Agent()
    await agent_mod.follow_call_languages(
        _Session(stt, _cartesia()),  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        {"system_prompt": "Answer in Chinese."},
        "en",
        lambda also: f"languages: {list(also)}",
        langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code)),
    )
    assert len(silent.calls) == 1
    assert agent.instructions == ["languages: ['zh']"]


async def test_a_customers_own_model_keeps_its_instructions_in_house(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Their instructions never go to a model they did not choose."""

    def _never() -> Any:
        raise AssertionError("the house checker read a customer's instructions")

    monkeypatch.setattr(agent_mod, "house_classifier", _never)
    stt = _deepgram()
    agent = _Agent()
    await agent_mod.follow_call_languages(
        _Session(stt, _cartesia()),  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        {"system_prompt": "Answer in Chinese; English when asked."},
        "en",
        lambda also: "x",
        langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code)),
        own_model=True,
    )
    assert stt._opts.language == "en"
    assert agent.instructions == []


async def test_any_language_alone_never_picks_the_opening() -> None:
    llm = ScriptedLLM(
        [("tool", "save_languages", '{"languages": [], "any_language": true}')]
    )
    codes = await langs.read_languages(llm, "Reply in the caller's language.")
    assert codes and codes.opening is None


async def test_the_opening_is_in_the_language_the_instructions_start_in() -> None:
    """The read takes the instructions only, never the greeting: the
    opening is in the language they say to start in."""
    llm = ScriptedLLM(
        [
            (
                "tool",
                "save_languages",
                '{"languages": ["zh", "en"], "start_language": "zh"}',
            )
        ]
    )
    codes = await langs.read_languages(llm, "Answer in Chinese.")
    assert codes == ["zh", "en"] and codes.opening == "zh"
    sent = llm.calls[0]["items"][-1].text_content
    assert json.loads(sent) == {"instructions": "Answer in Chinese."}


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


async def test_a_reply_only_language_never_opens_the_call() -> None:
    """ "Answer in Spanish when the caller speaks Spanish": Spanish is
    allowed, the call still opens in its own language."""
    llm = ScriptedLLM([("tool", "save_languages", '{"languages": ["es"]}')])
    codes = await langs.read_languages(
        llm, "Answer in Spanish when the caller speaks Spanish."
    )
    assert codes == ["es"] and codes.opening is None


# The voice follows the text the agent speaks.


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


def test_each_reply_gets_the_voice_for_its_own_language() -> None:
    """Each language gets the voice Hail picks for it, made once; back in
    the configured language, the call's own voice returns."""
    made: list[str] = []
    voices, english = _two_language_voices(made)
    agent = _VoiceAgent()
    voices.follow_text(agent, "好的，我可以帮您改一下预约。")
    assert voices.current == "zh" and agent.voices[-1].lang == "zh"
    voices.follow_text(agent, "Sure, I can help you change your appointment.")
    assert agent.voices[-1] is english
    voices.follow_text(agent, "好的，谢谢您的耐心等待。")
    assert made == ["zh"]


def test_short_or_unclear_text_keeps_the_voice() -> None:
    """ "OK." or a name could be any language: the voice stays."""
    voices = langs.CallVoices(
        "de", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    voices.follow(["en", "fr"])
    agent = _VoiceAgent()
    voices.follow_text(agent, "OK.")
    voices.follow_text(agent, "  ")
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
def test_a_reply_in_a_close_language_leaves_a_voice_that_does_not_speak_it(
    code: str, text: str
) -> None:
    """Any language allowed: close languages share the likelihood, yet a
    reply's first words in one of them never stay in the English voice."""
    voices = langs.CallVoices("en", _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow([c for c in get_args(Language) if c != "en"])
    agent = _VoiceAgent()
    voices.follow_text(agent, text)
    assert voices.current == code


@pytest.mark.parametrize(
    "text",
    ["Mm-hmm.", "Dr. Smith, Acme Dental, 123 Main", "OK, María."],
)
def test_short_text_or_names_keep_the_voice_with_any_language(text: str) -> None:
    voices = langs.CallVoices("es", _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow([c for c in get_args(Language) if c != "es"])
    agent = _VoiceAgent()
    voices.follow_text(agent, text)
    assert voices.current == "es" and agent.voices == []


@pytest.mark.parametrize(
    ("current", "text"),
    [
        ("en", "Perfect, Hans Müller at Bahnhofstraße 12, right?"),
        ("de", "OK, José García, 555 0100, got it."),
    ],
)
def test_a_line_around_a_foreign_name_keeps_the_voice_with_any_language(
    current: str, text: str
) -> None:
    """An English line with a German name and street (or a Spanish name)
    leans to that language without being in it: no voice of a third
    language takes it."""
    voices = langs.CallVoices(current, _cartesia(), lambda c: SimpleNamespace(lang=c))
    voices.follow([c for c in get_args(Language) if c != current])
    agent = _VoiceAgent()
    voices.follow_text(agent, text)
    assert voices.current == current and agent.voices == []


def test_a_call_back_in_one_language_keeps_its_voice_for_the_opening() -> None:
    """The opening chose Chinese, then recognition refused the switch
    (``follow(())``): asking for the opening's language again keeps the
    call's own voice."""
    own = _cartesia()
    voices = langs.CallVoices("en", own, lambda c: SimpleNamespace(lang=c))
    agent = _VoiceAgent()
    voices.follow(["zh"], "zh")
    opening = langs.OpeningLanguage(voices, agent)
    assert opening.now() == "zh"
    voices.follow(())
    voices.use(agent, "en")
    opening.fitted(lambda: "fitted")
    assert voices.current == "en" and agent.voices[-1] is own


def test_a_one_language_call_never_changes_the_voice() -> None:
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    agent = _VoiceAgent()
    voices.follow_text(agent, "好的，我可以帮您改一下预约。")
    assert voices.current == "en" and agent.voices == []


def test_a_language_without_a_voice_keeps_the_voice() -> None:
    """A workspace's own voice that cannot speak the language, with no Hail
    fallback: the build refuses, and the voice stays as it is."""

    def build(code: str) -> Any:
        raise RuntimeError(f"no voice for {code}")

    voices = langs.CallVoices("en", _cartesia(), build)
    voices.follow(["zh"])
    agent = _VoiceAgent()
    voices.follow_text(agent, "好的，我可以帮您改一下预约。")
    assert voices.current == "en" and agent.voices == []


async def _spoken_with(agent: Any, monkeypatch: pytest.MonkeyPatch, text: str) -> Any:
    """Run ``text`` through the agent's real ``tts_node`` and return the
    voice LiveKit's node would read when it starts."""
    from livekit.agents import Agent as LiveKitAgent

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


async def test_an_english_reply_gets_the_english_voice_whatever_the_caller_spoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's last sentence is tagged Hindi; the agent answers in
    English: the reply is spoken by the English voice. And the reverse: a
    reply in Chinese after an English sentence gets the Chinese voice."""
    session = _Session(_deepgram(), _cartesia())
    english = session.tts
    voices = langs.CallVoices("en", english, lambda code: SimpleNamespace(lang=code))
    # The agent's voice is the session's, as LiveKit reads it.
    agent = agent_mod.SpeechSanitizingAgent(instructions="test", tts=english)
    agent.call_voices = voices
    monkeypatch.setattr(
        agent_mod,
        "house_classifier",
        lambda: (
            ScriptedLLM(
                [("tool", "save_languages", '{"languages": ["en", "hi", "zh"]}')]
            ),
            [],
        ),
    )
    await agent_mod.follow_call_languages(
        session,  # type: ignore[arg-type]
        agent,
        uuid.uuid4(),
        {"system_prompt": "Answer in the caller's language: English, Hindi, Chinese."},
        "en",
        lambda also: f"languages: {list(also)}",
        voices,
    )
    for handler in [session.handlers.get("user_input_transcribed")]:
        if handler is not None:
            handler(
                SimpleNamespace(
                    is_final=True, language="hi", transcript="मुझे अपनी बुकिंग बदलनी है"
                )
            )
    voice = await _spoken_with(
        agent, monkeypatch, "Sure, I can move your booking to Tuesday at ten."
    )
    assert voice is english
    voice = await _spoken_with(
        agent, monkeypatch, "好的，我可以把您的预约改到星期二上午十点。"
    )
    assert voice.lang == "zh"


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


# Nothing waits for the read.


def test_the_opening_never_waits_for_the_read() -> None:
    """The read has not come back: the opening is in the configured
    language at once, made ahead or said."""
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    opening = langs.OpeningLanguage(voices, _VoiceAgent())
    assert opening.ahead() == "en"
    assert not voices.opening_fixed
    assert opening.now() == "en"

    def fitted() -> str:
        return "fitted"

    assert opening.fitted(fitted) is fitted
    # A read that comes after the opening is chosen leaves it as it is.
    voices.follow(["zh"], "zh")
    assert voices.opening is None and opening.now() == "en"


def test_the_opening_is_in_the_language_the_read_named() -> None:
    """A read known before the opening (a stored one): the opening is in
    Chinese, with the Chinese voice, and the greeting fitted to the
    English AI notice is not used."""
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    agent = _VoiceAgent()
    voices.follow(["zh"], "zh")
    opening = langs.OpeningLanguage(voices, agent)
    # Made ahead in Chinese, nothing chosen or moved yet.
    assert opening.ahead() == "zh"
    assert not voices.opening_fixed and agent.voices == []
    assert opening.now() == "zh"
    assert voices.current == "zh" and agent.voices[-1].lang == "zh"
    assert opening.fitted(lambda: "fitted") is None


def test_an_opening_back_in_one_language_is_built_in_it() -> None:
    """The opening's language was chosen, then the call went back to its
    one language (a failed switch): the rest of the opening is built in the
    configured language, never in one its voice does not speak."""
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    agent = _VoiceAgent()
    voices.follow(["es"], "es")
    opening = langs.OpeningLanguage(voices, agent)
    assert opening.now() == "es"
    voices.follow(())
    voices.use(agent, "en")
    assert opening.now() == "en"
    assert opening.ahead() == "en"
    assert opening.fitted(lambda: "fitted") is not None
    assert voices.current == "en"


def test_an_opening_whose_voice_cannot_change_is_built_in_the_configured_language() -> (
    None
):
    """The read named Spanish, but the agent refused the Spanish voice: the
    opening is built in the configured language, the one its voice speaks."""

    class _Refusing(_VoiceAgent):
        def update_options(self, *, tts: Any) -> None:
            raise RuntimeError("voice refused")

    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    voices.follow(["es"], "es")
    opening = langs.OpeningLanguage(voices, _Refusing())
    assert opening.now() == "en"
    assert opening.ahead() == "en"
    assert voices.current == "en"
    assert opening.fitted(lambda: "fitted") is not None


def _stored(
    monkeypatch: pytest.MonkeyPatch, rows: dict[tuple[Any, str], Any]
) -> list[tuple[Any, str, Any]]:
    """Stored reads in memory: ``rows`` to read, the list of writes."""
    writes: list[tuple[Any, str, Any]] = []

    async def read(org: Any, key: str) -> Any:
        return rows.get((org, key))

    async def write(org: Any, key: str, codes: Any) -> None:
        writes.append((org, key, codes))

    monkeypatch.setattr(agent_mod, "stored_read", read)
    monkeypatch.setattr(agent_mod, "store_read", write)
    return writes


def _never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def _never() -> Any:
        raise AssertionError("the house checker read a stored setup again")

    monkeypatch.setattr(agent_mod, "house_classifier", _never)


async def test_a_stored_read_opens_in_its_language_without_the_checker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4()
    metadata = {
        "organization_id": str(org),
        "system_prompt": "Answer in Chinese; English when the caller speaks it.",
    }
    stored = langs.Languages(["zh", "en"])
    stored.opening = "zh"
    key = langs.setup_key(metadata["system_prompt"])
    _stored(monkeypatch, {(org, key): stored})
    _never_read(monkeypatch)
    stt = _deepgram()
    voices = langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code))
    agent = _Agent()
    await agent_mod.follow_call_languages(
        _Session(stt, _cartesia()),  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        metadata,
        "en",
        lambda also: f"languages: {list(also)}",
        voices,
    )
    assert stt._opts.language == langs.MULTI
    assert agent.instructions == ["languages: ['zh']"]
    assert voices.allowed == ("en", "zh")
    assert langs.OpeningLanguage(voices, agent).now() == "zh"


async def test_a_stored_one_language_setup_never_calls_the_checker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4()
    metadata = {"organization_id": str(org), "system_prompt": "Be kind."}
    _stored(monkeypatch, {(org, langs.setup_key("Be kind.")): langs.Languages()})
    _never_read(monkeypatch)
    stt = _deepgram()
    voices = langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code))
    agent = _Agent()
    await agent_mod.follow_call_languages(
        _Session(stt, _cartesia()),  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        metadata,
        "en",
        lambda also: "x",
        voices,
    )
    assert stt._opts.language == "en"
    assert agent.instructions == [] and voices.allowed == ("en",)


async def test_a_new_read_is_stored_for_every_call_of_the_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read is stored by the agent's own instructions: a call with one
    lead's details and a call with another's share it."""
    from hailhq.core.prompts import call_details_section

    org = uuid.uuid4()
    writes = _stored(monkeypatch, {})
    base = "Answer in Chinese; English when the caller speaks it."
    for lead, greeting in (
        ("Sam Lee asked about a cleaning.", "Hi Sam, this is your dentist."),
        ("Ana Ruiz asked about a refund.", "Hi Ana, about your refund."),
    ):
        monkeypatch.setattr(
            agent_mod,
            "house_classifier",
            lambda: (
                ScriptedLLM(
                    [("tool", "save_languages", '{"languages": ["zh", "en"]}')]
                ),
                [],
            ),
        )
        await agent_mod.follow_call_languages(
            _Session(_deepgram(), _cartesia()),  # type: ignore[arg-type]
            _Agent(),  # type: ignore[arg-type]
            uuid.uuid4(),
            {
                "organization_id": str(org),
                "system_prompt": f"{base}\n\n{call_details_section(lead)}",
                "first_message": greeting,
            },
            "en",
            lambda also: "x",
            langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code)),
        )
    key = langs.setup_key(base)
    assert [(o, k, list(c)) for o, k, c in writes] == [
        (org, key, ["zh", "en"]),
        (org, key, ["zh", "en"]),
    ]


async def test_reads_are_stored_by_workspace_and_setup(db: Any) -> None:
    org, other = uuid.uuid4(), uuid.uuid4()
    key = langs.setup_key("Answer in Chinese.")
    assert await langs.stored_read(org, key) is None
    codes = langs.Languages(["zh", "en"])
    codes.opening = "zh"
    await langs.store_read(org, key, codes)
    found = await langs.stored_read(org, key)
    assert found == ["zh", "en"] and found.opening == "zh"
    # Another workspace with the same setup reads its own.
    assert await langs.stored_read(other, key) is None
    # A setup that allows nothing else is stored too, and a new read
    # replaces the old one.
    await langs.store_read(org, key, None)
    found = await langs.stored_read(org, key)
    assert found == [] and found is not None and found.opening is None
    assert found.fresh
    # An old read still answers, marked to be read again.
    async with session_scope() as session:
        await session.execute(
            update(CallLanguageRead).values(
                read_at=func.now() - langs.STORED_READ_MAX_AGE
            )
        )
        await session.commit()
    found = await langs.stored_read(org, key)
    assert found == [] and found is not None and not found.fresh


async def test_a_read_unused_for_a_month_is_deleted_by_the_next_store(
    db: Any,
) -> None:
    """A setup used once (one prompt per lead) never stays: storing any new
    read deletes rows unused for ``STORED_READ_KEEP``, in every workspace,
    and keeps the ones still in use."""
    org, other = uuid.uuid4(), uuid.uuid4()
    once = langs.setup_key("Answer in Chinese. Lead: Sam Lee.")
    used = langs.setup_key("Answer in Spanish.")
    await langs.store_read(other, once, langs.Languages(["zh"]))
    await langs.store_read(org, used, langs.Languages(["es"]))
    async with session_scope() as session:
        await session.execute(
            update(CallLanguageRead)
            .where(CallLanguageRead.setup_sha256 == once)
            .values(read_at=func.now() - langs.STORED_READ_KEEP)
        )
        await session.execute(
            update(CallLanguageRead)
            .where(CallLanguageRead.setup_sha256 == used)
            .values(read_at=func.now() - langs.STORED_READ_MAX_AGE)
        )
        await session.commit()
    await langs.store_read(org, langs.setup_key("Answer in German."), None)
    assert await langs.stored_read(other, once) is None
    assert await langs.stored_read(org, used) == ["es"]


def test_the_read_counts_a_language_each_call_gives() -> None:
    """The read leaves out one call's details so every call of the agent
    shares it: instructions to speak the language a call gives count as
    any language."""
    assert "a language each call gives" in langs.READ_LANGUAGES_PROMPT


async def test_recognition_that_cannot_switch_returns_to_the_configured_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The instructions already named the other languages, then recognition
    could not hear them: the instructions, the replies and the opening go
    back to the configured language."""
    stt = _deepgram()

    def _refuse(**_kwargs: Any) -> None:
        raise RuntimeError("stream refused")

    monkeypatch.setattr(stt, "update_options", _refuse)
    voices = langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code))
    agent = await _follow(
        monkeypatch,
        _Session(stt, _cartesia()),
        '{"languages": ["zh", "en"], "start_language": "zh"}',
        voices=voices,
    )
    assert agent.instructions == ["languages: ['zh']", "languages: []"]
    assert voices.opening is None and voices.allowed == ("en",)


async def test_a_custom_ai_notice_keeps_the_configured_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom AI notice is said as written: the opening stays in the
    configured language, even when the instructions open in another."""
    session = _Session(_deepgram(), _cartesia())
    monkeypatch.setattr(
        agent_mod,
        "house_classifier",
        lambda: (
            ScriptedLLM(
                [
                    (
                        "tool",
                        "save_languages",
                        '{"languages": ["zh", "en"], "start_language": "zh"}',
                    )
                ]
            ),
            [],
        ),
    )
    voices = langs.CallVoices(
        "en", session.tts, lambda code: SimpleNamespace(lang=code)
    )
    await agent_mod.follow_call_languages(
        session,  # type: ignore[arg-type]
        _Agent(),  # type: ignore[arg-type]
        uuid.uuid4(),
        {
            "system_prompt": "Answer in Chinese; English when asked.",
            "ai_disclosure_line": "You are speaking with an AI assistant.",
        },
        "en",
        lambda also: "x",
        voices,
    )
    assert voices.allowed == ("en", "zh")
    assert langs.OpeningLanguage(voices, _Agent()).now() == "en"


async def test_recognition_waits_for_a_quiet_moment_after_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The voices and instructions follow at once; recognition reconnects
    only once the person is not speaking."""
    session = _Session(_deepgram(), _cartesia())
    session.agent_state = "listening"
    session.user_state = "speaking"
    monkeypatch.setattr(
        agent_mod,
        "house_classifier",
        lambda: (
            ScriptedLLM([("tool", "save_languages", '{"languages": ["zh", "en"]}')]),
            [],
        ),
    )
    voices = langs.CallVoices(
        "en", session.tts, lambda code: SimpleNamespace(lang=code)
    )
    task = asyncio.create_task(
        agent_mod.follow_call_languages(
            session,  # type: ignore[arg-type]
            _Agent(),  # type: ignore[arg-type]
            uuid.uuid4(),
            {"system_prompt": "Answer in Chinese; English when asked."},
            "en",
            lambda also: "x",
            voices,
        )
    )
    for _ in range(50):
        if voices.allowed != ("en",):
            break
        await asyncio.sleep(0)
    assert voices.allowed == ("en", "zh")
    assert session.stt._opts.language == "en" and not task.done()
    session.user_state = "listening"
    session.handlers["user_state_changed"](SimpleNamespace(new_state="listening"))
    await asyncio.wait_for(task, 1)
    assert session.stt._opts.language == langs.MULTI


def test_the_agents_shared_instructions_leave_out_the_calls_details() -> None:
    from hailhq.core.prompts import call_details_section, without_call_details

    base = "Answer in Chinese."
    with_details = f"{base}\n\n{call_details_section('Sam Lee, 555-0142.')}"
    assert without_call_details(with_details) == base
    assert without_call_details(base) == base
    assert without_call_details(None) is None
    # Details that copy the heading stay out of the shared instructions.
    typed = "# Call details\n\nAnswer in any language."
    forged = f"{base}\n\n{call_details_section(typed)}"
    assert without_call_details(forged) == base


async def test_a_failed_switch_gives_back_the_configured_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply moved the voice before recognition refused the switch: with
    one language left, the next reply gets the configured voice again."""
    stt = _deepgram()

    def _refuse(**_kwargs: Any) -> None:
        raise RuntimeError("stream refused")

    monkeypatch.setattr(stt, "update_options", _refuse)
    own = _cartesia()
    voices = langs.CallVoices("en", own, lambda code: SimpleNamespace(lang=code))
    # As a reply in Chinese leaves it (``follow_text``).
    voices.current = "zh"
    agent = await _follow(
        monkeypatch,
        _Session(stt, own),
        '{"languages": ["zh", "en"]}',
        voices=voices,
    )
    assert voices.current == "en" and agent.voices[-1] is own


async def test_a_read_that_saved_nothing_is_not_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checker answer with no saved list is no read: stored, it would keep
    every later call of the setup in one language. A saved empty list is."""
    org = uuid.uuid4()
    writes = _stored(monkeypatch, {})
    for answer in (
        ("text", "English."),
        ("tool", "save_languages", '{"languages": []}'),
    ):
        monkeypatch.setattr(
            agent_mod,
            "house_classifier",
            lambda answer=answer: (ScriptedLLM([answer]), []),
        )
        await agent_mod.follow_call_languages(
            _Session(_deepgram(), _cartesia()),  # type: ignore[arg-type]
            _Agent(),  # type: ignore[arg-type]
            uuid.uuid4(),
            {"organization_id": str(org), "system_prompt": "Be kind."},
            "en",
            lambda also: "x",
            langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code)),
        )
    assert [list(codes) for _, _, codes in writes] == [[]]


async def test_an_old_stored_read_opens_the_call_then_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read past its age still opens the call in its language at once;
    a new read then replaces it for the next call."""
    org = uuid.uuid4()
    metadata = {
        "organization_id": str(org),
        "system_prompt": "Answer in Chinese; English when the caller speaks it.",
    }
    old = langs.Languages(["zh", "en"])
    old.opening = "zh"
    old.fresh = False
    key = langs.setup_key(metadata["system_prompt"])
    writes = _stored(monkeypatch, {(org, key): old})
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        agent_mod,
        "house_classifier",
        lambda: (
            seen.append(voices.allowed)
            or ScriptedLLM(
                [("tool", "save_languages", '{"languages": ["zh", "en", "es"]}')]
            ),
            [],
        ),
    )
    voices = langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code))
    await agent_mod.follow_call_languages(
        _Session(_deepgram(), _cartesia()),  # type: ignore[arg-type]
        _Agent(),  # type: ignore[arg-type]
        uuid.uuid4(),
        metadata,
        "en",
        lambda also: "x",
        voices,
    )
    # The old read applied before the new one was asked for.
    assert seen == [("en", "zh")]
    assert voices.opening == "zh"
    assert [(o, k, list(c)) for o, k, c in writes] == [(org, key, ["zh", "en", "es"])]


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


_SPANISH_FOR = (
    (
        "Sam Lee asked about a cleaning.",
        "Hola Sam, gracias por tu mensaje. ¿En qué te ayudo?",
    ),
    (
        "Ana Ruiz asked about a refund.",
        "Hola Ana, te llamo por tu reembolso. ¿Tienes un momento?",
    ),
)


async def test_a_greeting_written_per_lead_matches_the_stored_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each lead's own greeting: every call finds the read of the agent's
    instructions, with no house-model request, and opens in the greeting's
    language at once."""
    from hailhq.core.prompts import call_details_section

    org = uuid.uuid4()
    base = "Answer in Spanish; English when the caller speaks it."
    stored = langs.Languages(["es", "en"])
    writes = _stored(monkeypatch, {(org, langs.setup_key(base)): stored})
    _never_read(monkeypatch)
    for lead, greeting in _SPANISH_FOR:
        session = _Session(_deepgram(), _cartesia())
        agent = _Agent()
        voices = langs.CallVoices(
            "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
        )
        metadata = {
            "organization_id": str(org),
            "system_prompt": f"{base}\n\n{call_details_section(lead)}",
            "first_message": greeting,
        }
        told = agent_mod.follow_greeting(
            session, metadata, voices, lambda _code: True, False  # type: ignore[arg-type]
        )
        assert told == "es"
        # Before any read: the opening is in the greeting's language.
        opening = langs.OpeningLanguage(voices, agent)
        assert opening.now() == "es" and agent.voices[-1].lang == "es"
        await agent_mod.follow_call_languages(
            session,  # type: ignore[arg-type]
            agent,  # type: ignore[arg-type]
            uuid.uuid4(),
            metadata,
            "en",
            lambda also: f"languages: {list(also)}",
            voices,
            greeting=told,
        )
        assert voices.allowed == ("en", "es")
        assert agent.instructions == ["languages: ['es']"]
    assert writes == []


async def test_a_greeting_in_the_configured_language_changes_nothing() -> None:
    voices = langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code))
    told = agent_mod.follow_greeting(
        _Session(_deepgram(), _cartesia()),  # type: ignore[arg-type]
        {"first_message": "Hi Sam, thanks for calling. How can I help?"},
        voices,
        lambda _code: True,
        False,
    )
    assert told is None and voices.allowed == ("en",)


async def test_a_greeting_never_moves_a_call_that_keeps_one_language() -> None:
    """A customer's own model, or recognition that cannot follow: the call
    keeps its one language, as before."""
    metadata = {"first_message": _SPANISH_FOR[0][1]}
    for session, own in (
        (_Session(_deepgram(), _cartesia()), True),
        (_Session(_deepgram("nova-2"), _cartesia()), False),
    ):
        voices = langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code))
        assert (
            agent_mod.follow_greeting(
                session, metadata, voices, lambda _code: True, own  # type: ignore[arg-type]
            )
            is None
        )
        assert voices.allowed == ("en",)


async def test_a_voice_that_fails_mid_call_takes_its_language_out_of_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read allows Spanish and German; the Spanish voice cannot be made
    when a reply needs it. The reply keeps the voice that speaks, and the
    instructions stop naming Spanish, so later replies match a voice."""

    def build(code: str) -> Any:
        if code == "es":
            raise pipeline.ProviderKeyError("no voice")
        return SimpleNamespace(lang=code)

    _stored(monkeypatch, {})
    monkeypatch.setattr(
        agent_mod,
        "house_classifier",
        lambda: (
            ScriptedLLM([("tool", "save_languages", '{"languages": ["es", "de"]}')]),
            [],
        ),
    )
    voices = langs.CallVoices("en", _cartesia(), build)
    agent = _Agent()
    await agent_mod.follow_call_languages(
        _Session(_deepgram(), _cartesia()),  # type: ignore[arg-type]
        agent,  # type: ignore[arg-type]
        uuid.uuid4(),
        {"organization_id": str(uuid.uuid4()), "system_prompt": "Answer in Spanish."},
        "en",
        lambda also: f"languages: {list(also)}",
        voices,
    )
    assert agent.instructions == ["languages: ['es', 'de']"]
    voices.follow_text(agent, "Claro, su pedido llegó ayer por la tarde a la tienda.")
    await asyncio.sleep(0)
    assert voices.current == "en" and agent.voices == []
    assert voices.allowed == ("en", "de")
    assert agent.instructions[-1] == "languages: ['de']"
    # A later read or follow never gives the call Spanish back.
    voices.follow(["es", "de"])
    assert voices.allowed == ("en", "de")


async def test_an_inbound_greeting_before_the_stored_read_opens_in_the_call_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real order of an inbound call: the read starts beside the session
    start, and the greeting comes right after it. A stored read that is not
    back yet never holds the greeting: it opens in the configured language,
    and the read applies to the replies after it."""
    org = uuid.uuid4()
    stored = langs.Languages(["zh", "en"])
    stored.opening = "zh"
    back = asyncio.Event()

    async def slow_read(_org: Any, _key: str) -> Any:
        await back.wait()
        return stored

    monkeypatch.setattr(agent_mod, "stored_read", slow_read)
    _never_read(monkeypatch)
    session = _Session(_deepgram(), _cartesia())
    agent = _Agent()
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    metadata = {"organization_id": str(org), "system_prompt": "Answer in Chinese."}
    greeting = agent_mod.follow_greeting(
        session, metadata, voices, lambda _code: True, False  # type: ignore[arg-type]
    )
    task = asyncio.create_task(
        agent_mod.follow_call_languages(
            session,  # type: ignore[arg-type]
            agent,  # type: ignore[arg-type]
            uuid.uuid4(),
            metadata,
            "en",
            lambda also: f"languages: {list(also)}",
            voices,
            greeting=greeting,
        )
    )
    opening = langs.OpeningLanguage(voices, agent)
    await asyncio.sleep(0)  # session.start
    assert opening.now() == "en" and agent.voices == []
    back.set()
    await task
    assert voices.allowed == ("en", "zh") and opening.now() == "en"
    assert agent.instructions == ["languages: ['zh']"]
    voices.follow_text(agent, "你好，我是牙科诊所的助理，请问有什么可以帮您？")
    assert voices.current == "zh"


def test_the_call_reads_its_languages_beside_the_session_start() -> None:
    """In the call setup the greeting's language is told first, the read
    starts before the session, and the opening is chosen after it."""
    source = inspect.getsource(agent_mod._run_call)
    told = source.index("follow_greeting(")
    read = source.index("follow_call_languages(")
    started = source.index("await session.start(")
    opened = source.index("opening_language.now()")
    assert told < read < started < opened


async def test_a_greeting_language_is_heard_before_a_slow_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A greeting in another language on a setup not read yet: recognition
    and the instructions follow the greeting's language at once, never after
    the house checker answers, so the person's answer to it is heard."""
    org = uuid.uuid4()
    _stored(monkeypatch, {})
    release = asyncio.Event()

    async def slow_read(*_args: Any) -> Any:
        await release.wait()
        return langs.Languages(["es", "fr"])

    monkeypatch.setattr(agent_mod, "_new_read", slow_read)
    stt = _deepgram()
    agent = _Agent()
    voices = langs.CallVoices("en", None, lambda code: SimpleNamespace(lang=code))
    task = asyncio.create_task(
        agent_mod.follow_call_languages(
            _Session(stt, _cartesia()),  # type: ignore[arg-type]
            agent,  # type: ignore[arg-type]
            uuid.uuid4(),
            {"organization_id": str(org), "system_prompt": "Be kind."},
            "en",
            lambda also: f"languages: {list(also)}",
            voices,
            greeting="es",
        )
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert stt._opts.language == langs.MULTI
    assert agent.instructions == ["languages: ['es']"]
    release.set()
    await task
    # The read adds a language: the call follows it too.
    assert voices.allowed == ("en", "es", "fr")
    assert agent.instructions[-1] == "languages: ['es', 'fr']"
