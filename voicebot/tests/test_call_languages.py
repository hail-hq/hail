"""Calls whose instructions allow more than one language: the read of the
instructions, which recognizers and voices can follow, and the switch."""

from __future__ import annotations

import asyncio
import uuid
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import call_languages as langs
from hailhq.voicebot import pipeline
from livekit.agents import stt as agents_stt
from livekit.plugins import cartesia as cartesia_plugin
from livekit.plugins import deepgram as deepgram_plugin
from livekit.plugins import elevenlabs as elevenlabs_plugin
from livekit.plugins import speechmatics as speechmatics_plugin

from ._fakes import ScriptedLLM


def _deepgram(model: str = "nova-3") -> deepgram_plugin.STT:
    return deepgram_plugin.STT(api_key="test", model=model, language="en")


def _cartesia() -> cartesia_plugin.TTS:
    return cartesia_plugin.TTS(api_key="test", language="en")


def _elevenlabs() -> elevenlabs_plugin.TTS:
    return elevenlabs_plugin.TTS(api_key="test", voice_id="test")


async def test_the_read_keeps_known_languages_in_order() -> None:
    llm = ScriptedLLM([("tool", "save_languages", '{"languages": ["zh", "en", "zz"]}')])
    assert await langs.read_languages(llm, "Answer in Chinese.", None) == ["zh", "en"]
    assert llm.calls[0]["tool_choice"] == "required"


async def test_any_language_means_every_language_hail_speaks() -> None:
    llm = ScriptedLLM(
        [("tool", "save_languages", '{"languages": ["fr"], "any_language": true}')]
    )
    codes = await langs.read_languages(llm, "Reply in the caller's language.", None)
    assert codes is not None and codes[0] == "fr"
    assert {"en", "zh", "es", "de"} <= set(codes)


async def test_no_saved_language_is_none() -> None:
    llm = ScriptedLLM([("text", "English.")])
    assert await langs.read_languages(llm, "Be kind.", None) is None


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


def test_a_language_no_voice_of_the_call_speaks_is_not_offered() -> None:
    """A workspace's own voice provider without Hail's fallback: only the
    languages that provider speaks (ElevenLabs has no Thai voice in
    Hail's catalogue)."""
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


class _VoiceAgent:
    def __init__(self) -> None:
        self.voices: list[Any] = []

    def update_options(self, *, tts: Any) -> None:
        self.voices.append(tts)


def test_the_voice_follows_the_language_the_person_speaks() -> None:
    """Each language gets the voice Hail picks for it, made once; back in
    the configured language, the call's own voice returns."""
    english = _cartesia()
    made: list[str] = []

    def build(code: str) -> Any:
        made.append(code)
        return SimpleNamespace(language=code)

    agent = _VoiceAgent()
    follower = langs.LanguageFollower(
        agent, langs.CallVoices("en", english, build), ["en", "zh"]
    )
    follower.heard("zh-HK", "我想改一下预约")
    assert follower.current == "zh"
    assert agent.voices[-1].language == "zh"
    follower.heard("en-US", "Can we do Tuesday instead")
    assert agent.voices[-1] is english
    follower.heard("zh", "好的 谢谢")
    assert made == ["zh"]
    # A language the call does not allow leaves the voice as it is.
    follower.heard("fr", "Je voudrais un rendez-vous")
    follower.heard(None, "something else here")
    assert follower.current == "zh"
    assert len(agent.voices) == 3


def test_words_count_in_every_script() -> None:
    assert langs.word_count("Okay") == 1
    assert langs.word_count("Can we do Tuesday") == 4
    assert langs.word_count("我想改一下预约") == 7
    assert langs.word_count("予約を変更したい") == 8
    assert langs.word_count("  ") == 0


def test_a_one_word_final_does_not_move_the_voice() -> None:
    """ "OK" or a name gets a language tag too, often the wrong one."""
    agent = _VoiceAgent()
    follower = langs.LanguageFollower(
        agent,
        langs.CallVoices("de", _cartesia(), lambda code: SimpleNamespace(lang=code)),
        ["de", "en", "fr"],
    )
    follower.heard("en", "Okay")
    follower.heard("en", "  ")
    assert follower.current == "de"
    assert agent.voices == []


def test_a_language_without_a_voice_keeps_the_voice() -> None:
    """A workspace's own voice that cannot speak the language, with no Hail
    fallback: the build refuses, and the voice stays as it is."""

    def build(code: str) -> Any:
        raise RuntimeError(f"no voice for {code}")

    agent = _VoiceAgent()
    follower = langs.LanguageFollower(
        agent, langs.CallVoices("en", _cartesia(), build), ["en", "zh"]
    )
    follower.heard("zh", "请用中文说")
    assert follower.current == "en"
    assert agent.voices == []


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
    assert await langs.read_languages(llm, "  ", None) is None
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


async def test_a_call_whose_instructions_allow_more_follows_the_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt, tts = _deepgram(), _cartesia()
    session = _Session(stt, tts)
    voices = langs.CallVoices("en", tts, lambda code: SimpleNamespace(lang=code))
    agent = await _follow(
        monkeypatch,
        session,
        '{"languages": ["zh", "en"], "start_language": "zh"}',
        voices=voices,
    )
    assert stt._opts.language == langs.MULTI
    assert agent.instructions == ["languages: ['zh']"]
    # The instructions open in Chinese: the read names it for the opening,
    # which then gets a voice for Chinese. The call's own voice keeps its
    # language.
    assert voices.opening == "zh" and agent.voices == []
    opening = langs.OpeningLanguage(voices, agent)
    assert await opening() == "zh"
    opening.said()
    assert [v.lang for v in agent.voices] == ["zh"]
    assert tts._opts.language == "en"
    # A partial transcript does not move the voice.
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=False, language="en", transcript="Do you speak")
    )
    assert len(agent.voices) == 1
    # The caller answers in English: the call's own voice returns, and back
    # in Chinese, the Chinese voice.
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=True, language="en", transcript="Do you speak English")
    )
    assert agent.voices[-1] is tts
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=True, language="zh", transcript="我想改一下预约")
    )
    assert agent.voices[-1].lang == "zh"


async def test_a_phone_menus_prompts_never_pick_the_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded menu in another allowed language plays before the person
    answers: the voice stays with the language the person speaks."""
    stt, tts = _deepgram(), _cartesia()
    session = _Session(stt, tts)
    voices = langs.CallVoices("en", tts, lambda code: SimpleNamespace(lang=code))
    agent = await _follow(
        monkeypatch, session, '{"languages": ["en", "zh"]}', voices=voices
    )
    agent.phone_menu = SimpleNamespace(active=True)
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=True, language="zh", transcript="中文服务请按二")
    )
    agent.phone_menu.active = False
    opening = langs.OpeningLanguage(voices, agent)
    assert await opening() == "en"
    opening.said()
    assert agent.voices == []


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


async def test_recognition_that_cannot_switch_returns_to_the_configured_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The instructions already named the other languages, then recognition
    could not hear them: the instructions and the opening go back to the
    configured language."""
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
    assert voices.opening is None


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


async def test_a_read_after_the_opening_leaves_its_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opening was already spoken in the configured language: only the
    person's own sentences move the voice now."""
    tts = _cartesia()
    voices = langs.CallVoices("en", tts, lambda code: SimpleNamespace(lang=code))
    voices.opening_fixed = True
    agent = await _follow(
        monkeypatch,
        _Session(_deepgram(), tts),
        '{"languages": ["zh", "en"], "start_language": "zh"}',
        voices=voices,
    )
    assert agent.voices == []
    assert agent.instructions == ["languages: ['zh']"]


async def test_the_opening_is_spoken_in_the_language_it_opens_in() -> None:
    """The read named Chinese for the opening: the opening is in Chinese,
    with the Chinese voice, and the greeting fitted to the English AI
    notice is not used."""
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    agent = _VoiceAgent()
    voices.opening = "zh"
    voices.read_done.set()
    opening = langs.OpeningLanguage(voices, agent)
    assert await opening() == "zh"
    assert voices.current == "zh"
    assert agent.voices[-1].lang == "zh"
    assert opening.fitted(lambda: "fitted") is None
    assert voices.opening_fixed


async def test_audio_made_ahead_never_fixes_the_opening() -> None:
    """During answering machine detection the opening is made ahead only
    in the configured language, and nothing is chosen or moved yet."""
    english = _cartesia()
    voices = langs.CallVoices("en", english, lambda code: SimpleNamespace(lang=code))
    agent = _VoiceAgent()
    opening = langs.OpeningLanguage(voices, agent)
    voices.read_done.set()
    assert await opening.ahead() == "en"
    voices.opening = "zh"
    assert await opening.ahead() is None
    assert not voices.opening_fixed
    assert voices.current == "en" and agent.voices == []
    # Said after a phone menu: the opening's language is chosen then.
    assert await opening() == "zh"
    assert agent.voices[-1].lang == "zh"


async def test_the_opening_language_is_never_the_persons_last_words() -> None:
    """The person speaks another allowed language before the opening: the
    opening is still in the language its text opens in, with its voice."""
    english = _cartesia()
    voices = langs.CallVoices("en", english, lambda code: SimpleNamespace(lang=code))
    agent = _VoiceAgent()
    langs.LanguageFollower(agent, voices, ["en", "es"]).heard(
        "es", "Hola, buenas tardes"
    )
    assert voices.current == "es"
    voices.read_done.set()
    assert await langs.OpeningLanguage(voices, agent)() == "en"
    assert voices.current == "en"
    assert agent.voices[-1] is english


async def test_the_opening_language_is_chosen_once_and_keeps_its_voice() -> None:
    """The person's words move the voice after the opening's language was
    chosen: the opening keeps its language, and gets its voice back."""
    english = _cartesia()
    voices = langs.CallVoices("en", english, lambda code: SimpleNamespace(lang=code))
    agent = _VoiceAgent()
    follower = langs.LanguageFollower(agent, voices, ["en", "zh"])
    voices.read_done.set()
    opening = langs.OpeningLanguage(voices, agent)
    assert await opening() == "en"
    # Words said before the opening is over wait for it: no part of the
    # opening is made or said in another language's voice.
    follower.heard("zh", "你好，我想改一下预约")
    assert voices.current == "en"
    fitted = lambda: "fitted"
    assert opening.fitted(fitted) is fitted
    assert await opening() == "en"
    assert agent.voices == []
    # Once it is said, the voice follows what they said during it.
    opening.said()
    assert voices.current == "zh"
    assert await opening() == "en"
    assert voices.current == "zh"


async def test_a_slow_read_leaves_the_opening_in_the_configured_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(langs, "OPENING_LANGUAGE_WAIT_SECONDS", 0.01)
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    opening = langs.OpeningLanguage(voices, _VoiceAgent())
    assert await opening() == "en"
    fitted = lambda: "fitted"
    assert opening.fitted(fitted) is fitted


async def test_the_opening_never_waits_for_the_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read is done once the voice is set: the opening goes on while
    recognition waits for a moment to reconnect."""
    session = _Session(_deepgram(), _cartesia())
    session.agent_state = "listening"
    session.user_state = "speaking"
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
    await asyncio.wait_for(voices.read_done.wait(), 1)
    # The read names the opening's language but never moves the voice: a
    # phone menu worked before the greeting keeps the configured voice.
    assert voices.current == "en"
    assert await asyncio.wait_for(langs.OpeningLanguage(voices, _Agent())(), 1) == "zh"
    assert not task.done()  # still waiting to reconnect
    session.user_state = "listening"
    session.handlers["user_state_changed"](SimpleNamespace(new_state="listening"))
    await asyncio.wait_for(task, 1)


async def test_a_custom_ai_notice_keeps_the_configured_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom AI notice is said as written: the opening keeps the voice
    for the configured language, even when the instructions open in
    another. The person's words still move the voice later."""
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
    await asyncio.wait_for(
        agent_mod.follow_call_languages(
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
        ),
        1,
    )
    assert await langs.OpeningLanguage(voices, _Agent())() == "en"


async def test_nothing_to_follow_still_lets_the_opening_go() -> None:
    voices = langs.CallVoices(
        "en", _cartesia(), lambda code: SimpleNamespace(lang=code)
    )
    await agent_mod.follow_call_languages(
        _Session(_deepgram("nova-2"), _cartesia()),  # type: ignore[arg-type]
        _Agent(),  # type: ignore[arg-type]
        uuid.uuid4(),
        {},
        "en",
        lambda also: "x",
        voices,
    )
    assert voices.read_done.is_set()


async def test_any_language_alone_never_picks_the_opening() -> None:
    llm = ScriptedLLM(
        [("tool", "save_languages", '{"languages": [], "any_language": true}')]
    )
    codes = await langs.read_languages(llm, "Reply in the caller's language.", None)
    assert codes and codes.opening is None


async def test_the_opening_is_in_the_first_lines_language() -> None:
    """Instructions in Chinese, a greeting written in English: the opening
    stays English."""
    llm = ScriptedLLM(
        [
            (
                "tool",
                "save_languages",
                '{"languages": ["zh", "en"], "first_line_language": "en"}',
            )
        ]
    )
    codes = await langs.read_languages(
        llm, "Answer in Chinese.", "Hi, thanks for calling!"
    )
    assert codes == ["zh", "en"] and codes.opening == "en"
    # Without a first line, the language the instructions start in.
    llm = ScriptedLLM(
        [
            (
                "tool",
                "save_languages",
                (
                    '{"languages": ["zh", "en"], "first_line_language": "en",'
                    ' "start_language": "zh"}'
                ),
            )
        ]
    )
    codes = await langs.read_languages(llm, "Answer in Chinese.", None)
    assert codes is not None and codes.opening == "zh"


async def test_a_reply_only_language_never_opens_the_call() -> None:
    """ "Answer in Spanish when the caller speaks Spanish": Spanish is
    allowed, the call still opens in its own language."""
    llm = ScriptedLLM([("tool", "save_languages", '{"languages": ["es"]}')])
    codes = await langs.read_languages(
        llm, "Answer in Spanish when the caller speaks Spanish.", None
    )
    assert codes == ["es"] and codes.opening is None
