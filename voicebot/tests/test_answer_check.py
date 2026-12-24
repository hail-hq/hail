"""The call flow answer check: press 1 and detect, and the ringback."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from hailhq.voicebot import answer_check
from hailhq.voicebot.spoken_lines import spoken_lines
from livekit.agents.voice.amd import AMDCategory

from ._fakes import FakeJobContext

CALL_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _no_pickup_wait(monkeypatch):
    monkeypatch.setattr(answer_check, "ANSWER_PICKUP_SECONDS", 0)


LEG = f"fwd-{CALL_ID}-1"
OTHER = f"fwd-{CALL_ID}-2"
CALLER = "sip_caller"


class SayingAudio:
    """``LegAudio.say_to_leg`` that records what each leg heard."""

    def __init__(self, *, on_say=None) -> None:
        self.said: list[tuple[str, str]] = []
        self.on_say = on_say

    async def say_to_leg(self, leg, text, language, seconds) -> None:
        self.said.append((leg, text))
        if self.on_say is not None:
            self.on_say(leg, text)
        await asyncio.sleep(0)


def _dtmf(identity: str, digit: str = "1"):
    return SimpleNamespace(
        digit=digit, code=1, participant=SimpleNamespace(identity=identity)
    )


async def test_press_1_connects_on_1_from_that_leg():
    ctx = FakeJobContext()
    audio = SayingAudio(
        on_say=lambda leg, _t: ctx.room.emit("sip_dtmf_received", _dtmf(leg))
    )
    ok = await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=2,
    )
    assert ok is True
    assert ctx.room.handlers.get("sip_dtmf_received") == []


async def test_press_1_ignores_1_from_another_leg():
    ctx = FakeJobContext()
    audio = SayingAudio(
        on_say=lambda _l, _t: ctx.room.emit("sip_dtmf_received", _dtmf(OTHER))
    )
    ok = await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.2,
    )
    assert ok is False


async def test_press_1_ignores_other_keys():
    ctx = FakeJobContext()
    audio = SayingAudio(
        on_say=lambda leg, _t: ctx.room.emit("sip_dtmf_received", _dtmf(leg, "2"))
    )
    assert not await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164=None,
        language="en",
        recording=False,
        seconds=0.2,
    )


async def test_press_1_no_key_in_time_is_false():
    ctx = FakeJobContext()
    started = asyncio.get_running_loop().time()
    ok = await answer_check.press_1(
        ctx.room,
        SayingAudio(),
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.3,
    )
    assert ok is False
    assert asyncio.get_running_loop().time() - started >= 0.25


async def test_press_1_time_starts_after_the_first_prompt():
    # A long notice and prompt (a slow language, a long caller number) used
    # to eat the time to press: the key now counts for ``seconds`` after
    # the first prompt ends.
    ctx = FakeJobContext()

    class SlowPrompt(SayingAudio):
        async def say_to_leg(self, leg, text, language, seconds) -> None:
            self.said.append((leg, text))
            if len(self.said) == 1:
                await asyncio.sleep(0.3)
                asyncio.get_running_loop().call_later(
                    0.15, ctx.room.emit, "sip_dtmf_received", _dtmf(leg)
                )

    ok = await answer_check.press_1(
        ctx.room,
        SlowPrompt(),
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.2,
        prompt_seconds=1,
    )
    assert ok is True


async def test_press_1_first_prompt_is_cut_at_prompt_seconds():
    ctx = FakeJobContext()
    limits: list[float] = []

    class Stuck(SayingAudio):
        async def say_to_leg(self, leg, text, language, seconds) -> None:
            limits.append(seconds)
            self.said.append((leg, text))
            if len(self.said) == 1:
                await asyncio.sleep(seconds)

    started = asyncio.get_running_loop().time()
    ok = await answer_check.press_1(
        ctx.room,
        Stuck(),
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.1,
        prompt_seconds=0.2,
    )
    assert ok is False
    assert limits[0] <= 0.2
    assert asyncio.get_running_loop().time() - started < 0.6


async def test_press_1_says_prompt_twice_at_most():
    ctx = FakeJobContext()
    audio = SayingAudio()
    await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.2,
    )
    prompt = "Call from 1 5 5 5 5 5 5 0 1 0 0. Press 1 to take it."
    assert audio.said == [(LEG, prompt), (LEG, prompt)]


async def test_press_1_says_recording_notice_first_when_recording():
    ctx = FakeJobContext()
    audio = SayingAudio()
    await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=True,
        seconds=0.2,
    )
    texts = [text for _, text in audio.said]
    assert texts[0] == "This call is recorded."
    assert texts.count("This call is recorded.") == 1
    assert len(texts) == 3


async def test_hidden_caller_said_as_hidden_number():
    ctx = FakeJobContext()
    audio = SayingAudio()
    await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="anonymous",
        language="de",
        recording=False,
        seconds=0.1,
    )
    lines = spoken_lines("de")
    assert audio.said[0][1] == lines.answer_check_prompt.format(
        caller=lines.hidden_caller
    )


async def test_press_1_after_hangup_is_false():
    ctx = FakeJobContext()

    def _press_then_leave(leg, _text):
        ctx.room.emit("participant_disconnected", SimpleNamespace(identity=leg))

    ok = await answer_check.press_1(
        ctx.room,
        SayingAudio(on_say=_press_then_leave),
        LEG,
        caller_e164=None,
        language="en",
        recording=False,
        seconds=5,
    )
    assert ok is False


def test_ringback_has_tone_and_silence():
    on = answer_check.ringback_samples(0, 960)
    off = answer_check.ringback_samples(int(3 * answer_check.SAMPLE_RATE), 960)
    assert max(abs(v) for v in on) > 1000
    assert max(abs(v) for v in off) == 0


async def test_ringback_that_broke_off_starts_again(monkeypatch):
    """One ringback serves every ring step of a call: an audio error in one
    step must not leave the next steps silent."""
    sources = []

    class Source:
        def __init__(self, *_a) -> None:
            self.closed = False
            sources.append(self)

        async def capture_frame(self, _frame) -> None:
            if len(sources) == 1:
                raise RuntimeError("audio error")
            await asyncio.sleep(30)

        def clear_queue(self) -> None:
            pass

        async def aclose(self) -> None:
            self.closed = True

    class Local:
        async def publish_track(self, *_a):
            return SimpleNamespace(sid=f"TR_{len(sources)}")

        async def unpublish_track(self, _sid) -> None:
            pass

    monkeypatch.setattr(answer_check.rtc, "AudioSource", Source)
    monkeypatch.setattr(
        answer_check.rtc.LocalAudioTrack, "create_audio_track", lambda *_a: object()
    )
    ctx = SimpleNamespace(room=SimpleNamespace(local_participant=Local()))
    state: dict = {}
    await answer_check.start_caller_ringback(ctx, CALL_ID, state)
    await asyncio.sleep(0.01)
    await answer_check.start_caller_ringback(ctx, CALL_ID, state)
    await asyncio.sleep(0.01)
    assert len(sources) == 2 and sources[0].closed
    # Still playing: a further step starts no second one.
    await answer_check.start_caller_ringback(ctx, CALL_ID, state)
    assert len(sources) == 2
    await answer_check.stop_caller_ringback(state)
    assert sources[1].closed


# --- detect -------------------------------------------------------------------


class _Model:
    async def aclose(self) -> None:
        pass


@pytest.fixture
def leg_models(monkeypatch):
    monkeypatch.setattr(
        answer_check, "build_leg_classifier", lambda *_a: (_Model(), _Model())
    )

    class _Audio:
        def __init__(self, *a, **k) -> None:
            pass

        def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        def frame(self):
            return object()

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(answer_check, "PickupAudio", _Audio)


def _classify(monkeypatch, result=None, error=None):
    async def _fake(*_a, **_k):
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(answer_check, "transcribe_and_classify", _fake)


async def _detect(ctx):
    return await answer_check.detect(
        ctx.room, CALL_ID, LEG, org_cfgs=None, language="en", seconds=0
    )


async def test_detect_machine(monkeypatch, leg_models):
    for category in (AMDCategory.MACHINE_VM, AMDCategory.MACHINE_IVR):
        _classify(monkeypatch, ("leave a message after the tone", category))
        assert await _detect(FakeJobContext()) == "machine"


async def test_detect_person(monkeypatch, leg_models):
    _classify(monkeypatch, ("hello?", AMDCategory.HUMAN))
    assert await _detect(FakeJobContext()) == "person"


async def test_detect_no_verdict_on_error(monkeypatch, leg_models):
    _classify(monkeypatch, error=RuntimeError("provider down"))
    assert await _detect(FakeJobContext()) == "no_verdict"
    _classify(monkeypatch, ("", None))
    assert await _detect(FakeJobContext()) == "no_verdict"


async def test_detect_no_models_is_no_verdict(monkeypatch):
    monkeypatch.setattr(answer_check, "build_leg_classifier", lambda *_a: None)
    assert await _detect(FakeJobContext()) == "no_verdict"


async def test_the_prompt_waits_for_the_persons_hello(monkeypatch):
    """The prompt starts at the person's first sound, not before."""
    monkeypatch.setattr(answer_check, "ANSWER_PICKUP_SECONDS", 5)
    heard = []

    async def speaks(room, leg, vad, seconds):
        heard.append((leg, seconds))
        return True  # they said hello at once

    monkeypatch.setattr(answer_check, "contact_speaks", speaks)
    started = asyncio.get_running_loop().time()
    await answer_check.wait_for_hello(object(), LEG, vad=object())
    assert heard == [(LEG, 5)]
    assert asyncio.get_running_loop().time() - started < 1


async def test_the_prompt_waits_the_short_time_without_speech(monkeypatch):
    monkeypatch.setattr(answer_check, "ANSWER_PICKUP_SECONDS", 0.05)
    started = asyncio.get_running_loop().time()
    await answer_check.wait_for_hello(object(), LEG, vad=None)
    assert asyncio.get_running_loop().time() - started >= 0.05


async def test_press_1_waits_for_hello_before_the_prompt(monkeypatch):
    order = []

    async def hello(room, leg, vad):
        order.append("hello")

    monkeypatch.setattr(answer_check, "wait_for_hello", hello)
    audio = SayingAudio(on_say=lambda leg, text: order.append("prompt"))
    await answer_check.press_1(
        FakeJobContext().room,
        audio,
        LEG,
        caller_e164="+15555550199",
        language="en",
        recording=False,
        seconds=0,
        prompt_seconds=0.1,
    )
    assert order[:2] == ["hello", "prompt"]


async def test_a_hang_up_while_waiting_for_hello_ends_the_check(monkeypatch):
    """A leg that leaves before the prompt starts is not held for the
    whole prompt and key time."""
    ctx = FakeJobContext()

    async def hello(room, leg, vad):
        room.emit("participant_disconnected", SimpleNamespace(identity=leg))
        await asyncio.sleep(5)

    monkeypatch.setattr(answer_check, "wait_for_hello", hello)
    started = asyncio.get_running_loop().time()
    passed = await answer_check.press_1(
        ctx.room,
        SayingAudio(),
        LEG,
        caller_e164="+15555550199",
        language="en",
        recording=False,
        seconds=5,
        prompt_seconds=5,
    )
    assert passed is False
    assert asyncio.get_running_loop().time() - started < 1
