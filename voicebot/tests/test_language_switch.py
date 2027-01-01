"""The call moves into the language the person asks for: recognition, turn
detection and voice together, or nothing at all."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from hailhq.core.agent_tools.spec import Refusal, ToolContext
from hailhq.core.agent_tools.switch_language import (
    NOT_NOW,
    NOT_SUPPORTED,
    SPEC,
    language_code,
)
from hailhq.voicebot import language_switch as mod
from hailhq.voicebot.call_languages import CallVoices
from hailhq.voicebot.pipeline import ProviderKeyError, Recognizer
from livekit.agents import APIConnectionError
from livekit.agents import stt as agents_stt


class _Stream:
    """Reports the audio it got, or fails as a refused connection does."""

    def __init__(self, fails: bool) -> None:
        self.fails = fails
        self.closed = False

    def push_frame(self, _frame: Any) -> None: ...
    def flush(self) -> None: ...
    def end_input(self) -> None: ...

    def __aiter__(self) -> Any:
        return self

    async def __anext__(self) -> Any:
        if self.fails:
            raise APIConnectionError("refused")
        return SimpleNamespace(type="recognition_usage")

    async def aclose(self) -> None:
        self.closed = True


class _Stt:
    def __init__(self, code: str, fails: bool = False) -> None:
        self.code, self.fails, self.closed = code, fails, False

    def stream(self, **_kwargs: Any) -> _Stream:
        return _Stream(self.fails)

    async def aclose(self) -> None:
        self.closed = True


class _Voice(_Stt):
    pass


class _Call:
    """One call: its session, its agent and the switch under test."""

    def __init__(self, *, allowed: tuple[str, ...] = ("en",), **broken: Any) -> None:
        self.broken = broken
        self.stt: Any = _Stt("en")
        self.turns = "semantic"
        self.voice: Any = None
        self.keyterms: list[list[str]] = []
        self.named: list[str] = []
        self.made: list[_Stt] = []
        self.session = SimpleNamespace(
            stt=self.stt,
            turn_detection=self.turns,
            user_state="listening",
            update_options=self._session_options,
        )
        voices = CallVoices("en", _Voice("en"), self._voice)
        voices.allowed = allowed
        self.voices = voices
        self.switch = mod.LanguageSwitch(
            self.session,
            voices,
            recognizer=self._recognizer,
            speaks=lambda code: code not in broken.get("no_voice", ()),
        )
        self.switch.agent = SimpleNamespace(update_options=self._agent_options)
        self.switch.on_switched = self._name

    def _voice(self, code: str) -> _Voice:
        if code in self.broken.get("voice_fails", ()):
            raise RuntimeError("no voice")
        return _Voice(code)

    def _recognizer(self, code: str) -> Recognizer:
        if code in self.broken.get("own_provider_deaf", ()):
            raise ProviderKeyError("not heard")
        stt = _Stt(code, fails=code in self.broken.get("stt_fails", ()))
        self.made.append(stt)
        return Recognizer(stt, "stt" if code == "pl" else "semantic")

    def _session_options(self, **options: Any) -> None:
        if "turn_detection" in options:
            if options["turn_detection"] == self.broken.get("turns_fail"):
                raise RuntimeError("no such turn detection")
            self.turns = options["turn_detection"]
        if "keyterms" in options:
            self.keyterms.append(options["keyterms"])

    def _agent_options(self, *, stt: Any = None, tts: Any = None) -> None:
        if stt is not None:
            self.stt = stt
        if tts is not None:
            self.voice = tts

    async def _name(self, code: str) -> None:
        self.named.append(code)

    def now(self) -> tuple[str, str, str]:
        return self.stt.code, self.turns, self.voices.current


async def test_recognition_turns_voice_and_instructions_change_together():
    call = _Call()
    assert await call.switch("pl") == "switched"
    assert call.now() == ("pl", "stt", "pl")
    assert call.voice.code == "pl" and call.named == ["pl"]
    # One language at a time: the reply's text never picks another voice.
    assert call.voices.allowed == ("pl",)


async def test_going_back_reuses_the_calls_own_recognizer():
    call = _Call()
    own = call.stt
    await call.switch("pl")
    call.session.stt = own  # the session keeps the one it started with
    assert await call.switch("en") == "switched"
    assert call.stt is own and call.now() == ("en", "semantic", "en")
    assert len(call.made) == 1
    await call.switch.aclose()
    assert call.made[0].closed and not own.closed


@pytest.mark.parametrize(
    "broken, answer",
    [
        ({"stt_fails": ("pl",)}, "failed"),
        ({"voice_fails": ("pl",)}, "failed"),
        ({"turns_fail": "stt"}, "failed"),
        ({"no_voice": ("pl",)}, "unsupported"),
        ({"own_provider_deaf": ("pl",)}, "unsupported"),
    ],
)
async def test_a_switch_that_cannot_work_changes_nothing(broken, answer):
    call = _Call(**broken)
    before = call.now(), call.stt
    assert await call.switch("pl") == answer
    assert (call.now(), call.stt) == before
    assert call.voice is None or call.voice.code == "en"
    assert call.named == []
    # The next request, for a language that works, is not held up.
    assert await call.switch("fr") == "switched"


async def test_the_persons_name_goes_to_each_recognizer_that_takes_it(monkeypatch):
    monkeypatch.setattr(mod, "stt_takes_keyterms", lambda stt: stt.code != "pl")
    call = _Call()
    call.switch.keyterms = ["Sam Lee"]
    await call.switch("pl")
    assert call.keyterms == [[]]
    await call.switch("en")
    assert call.keyterms[-1] == ["Sam Lee"]


async def test_a_call_that_follows_only_moves_its_voice():
    """Its recognizer hears every language it follows already."""
    call = _Call(allowed=("en", "fr"))
    call.switch.follows = True
    own = call.stt
    assert await call.switch("fr") == "switched"
    assert call.stt is own and call.made == []
    assert call.voices.current == "fr" and call.voices.allowed == ("en", "fr")
    # One it does not hear gets its own recognizer, as on any other call.
    assert await call.switch("pl") == "switched"
    assert call.now() == ("pl", "stt", "pl") and call.voices.allowed == ("pl",)


async def test_a_failed_switch_keeps_the_following():
    call = _Call(allowed=("en", "fr"), turns_fail="stt")
    call.switch.follows = True
    assert await call.switch("pl") == "failed"
    assert call.voices.allowed == ("en", "fr") and call.switch.follows
    assert call.now() == ("en", "semantic", "en")


async def test_it_waits_while_the_person_speaks(monkeypatch):
    call = _Call()
    call.session.user_state = "speaking"
    task = asyncio.create_task(call.switch("pl"))
    await asyncio.sleep(0.2)
    assert call.stt.code == "en"
    call.session.user_state = "listening"
    # The recognizer still sends their last words after they fall silent.
    await asyncio.sleep(0.2)
    assert call.stt.code == "en"
    assert await task == "switched"
    # Never for long: a noisy line cannot hold it up.
    monkeypatch.setattr(mod, "QUIET_SECONDS", 0.1)
    call.session.user_state = "speaking"
    assert await call.switch("fr") == "switched"


async def test_last_words_said_while_the_parts_are_made_are_kept(monkeypatch):
    """They fell silent just before the wait, then spoke again in it."""
    call = _Call()
    call.session.user_state = "speaking"

    async def opens(_stt: Any) -> bool:
        await asyncio.sleep(0.2)
        call.session.user_state = "listening"
        return True

    monkeypatch.setattr(mod, "opens", opens)
    task = asyncio.create_task(call.switch("pl"))
    await asyncio.sleep(0.4)
    assert call.stt.code == "en"
    call.session.user_state = "speaking"
    await asyncio.sleep(0.5)
    assert call.stt.code == "en"
    call.session.user_state = "listening"
    assert await task == "switched"


async def test_one_working_recognizer_of_two_is_enough(monkeypatch):
    pair = object.__new__(agents_stt.FallbackAdapter)
    pair._stt_instances = [_Stt("fr", fails=True), _Stt("fr")]
    assert await mod.opens(pair)
    pair._stt_instances = [_Stt("fr", fails=True)]
    assert not await mod.opens(pair)


def _ctx(switch: Any) -> ToolContext:
    return ToolContext(
        call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        api=None,
        hangup=None,
        send_dtmf=None,
        switch_language=switch,
    )


async def test_the_tool_tells_the_model_what_happened():
    asked: list[str] = []

    def says(answer: str) -> Any:
        async def switch(code: str) -> str:
            asked.append(code)
            return answer

        return switch

    done = await SPEC.execute(_ctx(says("switched")), {"language": "pt-BR"})
    assert "hear and speak Portuguese" in done and not isinstance(done, Refusal)
    no = await SPEC.execute(_ctx(says("unsupported")), {"language": "fr"})
    assert no is NOT_SUPPORTED and "one sentence" in no
    assert await SPEC.execute(_ctx(says("failed")), {"language": "fr"}) is NOT_NOW
    assert asked == ["pt", "fr", "fr"]
    for unknown in ("xx", "", None):
        ctx = _ctx(says("switched"))
        assert await SPEC.execute(ctx, {"language": unknown}) is NOT_SUPPORTED


@pytest.mark.parametrize(
    "asked, code",
    [("fr", "fr"), ("zh_TW", "zh"), ("nb", "no"), ("fil-PH", "tl"), ("iw", "he")],
)
def test_a_language_is_found_by_any_of_its_codes(asked, code):
    assert language_code(asked) == code
