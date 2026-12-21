"""Calls whose instructions allow more than one language: the read of the
instructions, which recognizers and voices can follow, and the switch."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import call_languages as langs
from hailhq.voicebot.spell import WithoutSpellTags
from livekit.agents import stt as agents_stt
from livekit.agents import tts as agents_tts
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


def test_a_language_counts_only_when_every_voice_speaks_it() -> None:
    cartesia = _cartesia()
    assert langs.tts_speaks(cartesia, "zh")
    assert not langs.tts_speaks(cartesia, "xx")
    chain = agents_tts.FallbackAdapter([cartesia, WithoutSpellTags(_elevenlabs())])
    assert langs.tts_speaks(chain, "es")
    assert langs.usable_languages(["zh", "en", "es"], "en", cartesia) == ["zh", "es"]


def test_the_voice_follows_the_language_the_person_speaks() -> None:
    cartesia = _cartesia()
    follower = langs.LanguageFollower(cartesia, ["en", "zh"], "en")
    follower.heard("zh-HK")
    assert follower.current == "zh"
    assert cartesia._opts.language == "zh"
    # A language the call does not allow leaves the voice as it is.
    follower.heard("fr")
    assert follower.current == "zh"
    follower.heard(None)
    assert cartesia._opts.language == "zh"


class _Session:
    def __init__(self, stt: Any, tts: Any) -> None:
        self.stt = stt
        self.tts = tts
        self.handlers: dict[str, Any] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler


class _Agent:
    def __init__(self) -> None:
        self.instructions: list[str] = []

    async def update_instructions(self, text: str) -> None:
        self.instructions.append(text)


async def _follow(monkeypatch, session: _Session, saved: str) -> _Agent:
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
    )
    return agent


async def test_a_call_whose_instructions_allow_more_follows_the_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt, tts = _deepgram(), _cartesia()
    session = _Session(stt, tts)
    agent = await _follow(monkeypatch, session, '{"languages": ["zh", "en"]}')
    assert stt._opts.language == langs.MULTI
    assert agent.instructions == ["languages: ['zh']"]
    session.handlers["user_input_transcribed"](
        SimpleNamespace(is_final=True, language="zh")
    )
    assert tts._opts.language == "zh"


async def test_a_one_language_call_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt = _deepgram()
    agent = await _follow(
        monkeypatch, _Session(stt, _cartesia()), '{"languages": ["en"]}'
    )
    assert stt._opts.language == "en"
    assert agent.instructions == []


async def test_a_language_the_voice_cannot_speak_is_not_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt = _deepgram()
    voice = SimpleNamespace()  # a voice Hail does not know speaks no extra language
    agent = await _follow(
        monkeypatch, _Session(stt, voice), '{"languages": ["zh", "en"]}'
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
    )
    assert stt._opts.language == "en"
    assert agent.instructions == []
