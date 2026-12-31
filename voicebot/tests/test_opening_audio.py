"""The outbound opening line is synthesized while AMD listens and played
from that audio, without changing what is said."""

import asyncio
import dataclasses
import inspect
from types import SimpleNamespace

import pytest
from hailhq.voicebot.agent import (
    SpeechSanitizingAgent,
    opening_parts,
    say_recording_notice,
    speak_greeting,
)
from hailhq.voicebot.opening_audio import OpeningAudio
from livekit import rtc
from livekit.agents import AgentSession, APIConnectionError
from livekit.agents import tts as agents_tts
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS
from livekit.agents.voice import io
from livekit.agents.voice.generation import _TTSGenerationData, perform_tts_inference

from ._fakes import FakeAnnouncingSession

LINE = "Hi, this is an AI assistant calling for Northgate Dental."


class _Voice(agents_tts.TTS):
    """Speaks one silent frame per request, or fails, and records its text."""

    def __init__(self, *, fails: int = 0) -> None:
        super().__init__(
            capabilities=agents_tts.TTSCapabilities(streaming=False),
            sample_rate=24000,
            num_channels=1,
        )
        self.fails = fails
        self.heard: list[str] = []

    def synthesize(self, text, *, conn_options=DEFAULT_API_CONNECT_OPTIONS):
        self.heard.append(text)
        return _Speech(tts=self, input_text=text, conn_options=conn_options)


class _Speech(agents_tts.ChunkedStream):
    async def _run(self, output_emitter):
        if self._tts.fails:
            self._tts.fails -= 1
            raise APIConnectionError("down")
        output_emitter.initialize(
            request_id="r", sample_rate=24000, num_channels=1, mime_type="audio/pcm"
        )
        output_emitter.push(b"\0\0" * 240)


async def _frames(audio) -> list[rtc.AudioFrame]:
    return [frame async for frame in audio]


async def _line(text: str | None = LINE):
    return [text] if text else []


async def test_the_line_is_synthesized_early_through_the_agents_voice():
    voice = _Voice()
    agent = SpeechSanitizingAgent(instructions="test")
    async with AgentSession(tts=voice) as session:
        await session.start(agent=agent)
        opening = OpeningAudio(session, agent)
        opening.start(_line)
        await opening._task
        assert voice.heard == [LINE]
        audio = opening.audio_for(LINE)
        assert audio is not None
        assert await _frames(audio)
        # Played from the early audio, not synthesized again.
        assert voice.heard == [LINE]
        await opening.aclose()


async def test_a_failed_early_synthesis_leaves_the_line_to_the_greeting():
    # Every try the voice's own retries make fails.
    voice = _Voice(fails=DEFAULT_API_CONNECT_OPTIONS.max_retry + 1)
    agent = SpeechSanitizingAgent(instructions="test")
    async with AgentSession(tts=voice) as session:
        await session.start(agent=agent)
        opening = OpeningAudio(session, agent)
        opening.start(_line)
        await opening._task
        # Nothing prepared: the greeting synthesizes the line as usual.
        assert opening.audio_for(LINE) is None
        await opening.aclose()


class _Opening(OpeningAudio):
    """OpeningAudio with a scripted synthesis: frames arrive on demand."""

    def __init__(self, *, tts: object = object()) -> None:
        session = type("S", (), {"tts": tts})()
        super().__init__(session, agent=None)  # type: ignore[arg-type]
        self.calls: list[str] = []
        self.feed: asyncio.Queue = asyncio.Queue()

    def _synthesize(self, text):
        """Frames come from ``feed``; None ends the line, an exception fails
        it as LiveKit reports a voice that failed after its retries."""
        self.calls.append(text)
        data = SimpleNamespace(audio_ch=None, error=None)

        async def frames():
            while (item := await self.feed.get()) is not None:
                if isinstance(item, Exception):
                    data.error = item
                    return
                yield item

        async def idle() -> bool:
            return True

        data.audio_ch = frames()
        return asyncio.ensure_future(idle()), data


def _frame() -> rtc.AudioFrame:
    return rtc.AudioFrame(
        data=b"\0\0" * 160, sample_rate=16000, num_channels=1, samples_per_channel=160
    )


async def test_frames_still_arriving_are_played_as_they_come():
    opening = _Opening()
    opening.start(_line)
    first, second = _frame(), _frame()
    await opening.feed.put(first)
    await asyncio.sleep(0)
    audio = opening.audio_for(LINE)
    assert audio is not None
    played = asyncio.create_task(_frames(audio))
    await asyncio.sleep(0)
    await opening.feed.put(second)
    await opening.feed.put(None)
    assert await played == [first, second]
    assert opening.calls == [LINE]
    await opening.aclose()


async def test_a_line_that_ends_without_audio_is_synthesized_at_play_time():
    opening = _Opening()
    opening.start(_line)
    await asyncio.sleep(0)
    audio = opening.audio_for(LINE)
    assert audio is not None
    played = asyncio.create_task(_frames(audio))
    await asyncio.sleep(0)
    # The early synthesis ends with no audio; play time asks again.
    await opening.feed.put(None)
    frame = _frame()
    await opening.feed.put(frame)
    await opening.feed.put(None)
    assert await played == [frame]
    assert opening.calls == [LINE, LINE]
    await opening.aclose()


async def test_a_voice_that_fails_mid_line_leaves_the_line_to_the_greeting():
    opening = _Opening()
    opening.start(_line)
    await opening.feed.put(_frame())
    await opening.feed.put(RuntimeError("voice dropped"))
    await opening._task
    # Half a greeting is never played: the greeting synthesizes it again.
    assert opening.audio_for(LINE) is None


async def test_a_voice_that_fails_while_it_plays_is_reported():
    """The handle of a say that was handed audio never shows it."""
    opening = _Opening()
    opening.start(_line)
    await opening.feed.put(_frame())
    await asyncio.sleep(0)
    played = asyncio.create_task(_frames(opening.audio_for(LINE)))
    await asyncio.sleep(0)
    assert opening.cut_short == set()
    await opening.feed.put(RuntimeError("voice dropped"))
    await played
    assert opening.cut_short == {LINE}


async def test_a_line_synthesized_again_that_fails_is_reported():
    opening = _Opening()
    opening.start(_line)
    await asyncio.sleep(0)
    played = asyncio.create_task(_frames(opening.audio_for(LINE)))
    await asyncio.sleep(0)
    await opening.feed.put(None)  # no audio ahead of time
    await opening.feed.put(RuntimeError("voice dropped"))
    assert await played == []
    assert opening.cut_short == {LINE}


async def test_audio_being_played_survives_aclose():
    opening = _Opening()
    opening.start(_line)
    frame = _frame()
    await opening.feed.put(frame)
    await opening.feed.put(None)
    await opening._task
    audio = opening.audio_for(LINE)
    assert audio is not None
    await opening.aclose()
    assert await _frames(audio) == [frame]


async def test_another_line_is_not_played_from_the_early_audio():
    opening = _Opening()
    opening.start(_line)
    await asyncio.sleep(0)
    assert opening.audio_for("Hi, a different line.") is None
    await opening.aclose()


async def test_a_line_claimed_before_it_is_ready_is_never_synthesized():
    opening = _Opening()
    ready = asyncio.Event()

    async def line():
        await ready.wait()
        return [LINE]

    opening.start(line)
    await asyncio.sleep(0)
    assert opening.audio_for(LINE) is None
    ready.set()
    await opening._task
    assert opening.calls == []


async def test_close_stops_a_synthesis_waiting_for_the_answer():
    opening = _Opening()
    answered = asyncio.Event()

    async def line():
        await answered.wait()
        return [LINE]

    opening.start(line)
    await opening.aclose()
    assert opening._task.cancelled()
    assert opening.calls == []


async def test_no_voice_means_no_early_synthesis():
    opening = _Opening(tts=None)
    opening.start(_line)
    assert opening._task is None
    assert opening.audio_for(LINE) is None


async def test_the_greeting_plays_the_early_audio_for_its_line():
    played = object()

    class Prepared:
        def __init__(self):
            self.asked: list[str] = []

        def audio_for(self, text):
            self.asked.append(text)
            return played

    class Session(FakeAnnouncingSession):
        def say(self, text, *, allow_interruptions, audio=None):
            self.audio = audio
            return super().say(text, allow_interruptions=allow_interruptions)

    session = Session()
    prepared = Prepared()
    metadata = {"first_message": "Calling about your order.", "org_name": "Acme"}
    await speak_greeting(session, metadata, opening=prepared)
    [(line, _)] = opening_parts(metadata, None)
    assert prepared.asked == [line]
    assert session.say_calls == [(line, True)]
    assert session.audio is played


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"ai_disclosure": False},
        {"first_message": "Calling about your order."},
        {"first_message": "Calling about your order.", "ai_disclosure": False},
        {"first_message": "Hey, this is Sam!", "direction": "inbound"},
    ],
)
async def test_the_prepared_line_is_the_line_the_greeting_says(metadata):
    session = FakeAnnouncingSession()
    await speak_greeting(session, metadata)
    assert session.say_calls == opening_parts(metadata, None)


@pytest.mark.parametrize("blank", ["", "   ", "\t\n "])
@pytest.mark.parametrize(
    "metadata",
    [{}, {"ai_disclosure": False}, {"direction": "inbound", "org_name": "Acme"}],
)
def test_a_blank_first_message_prepares_the_line_with_no_first_message(metadata, blank):
    """The early audio is made for the same line as with no greeting at all,
    so a greeting saved as only spaces never reaches the voice."""
    assert opening_parts({**metadata, "first_message": blank}, None) == opening_parts(
        metadata, None
    )


def test_livekit_tts_inference_keeps_the_arguments_used():
    """Private in livekit-agents 1.8.10 (``voice/generation.py``): the same
    function a ``say`` uses, so the early audio matches the usual audio."""
    params = inspect.signature(perform_tts_inference).parameters
    assert {
        "node",
        "input",
        "model_settings",
        "text_transforms",
        "model",
        "provider",
    } <= set(params)
    # The result fields read: the frames, and why the synthesis ended.
    assert {"audio_ch", "error"} <= {
        f.name for f in dataclasses.fields(_TTSGenerationData)
    }


async def test_lines_prepared_together_are_synthesized_in_order():
    """An opening said in parts: each part has its own early audio, the
    later one ready while the first plays."""
    opening = _Opening()
    second_line = "Calling about your order."
    opening.prepare([LINE, second_line])
    first, second = _frame(), _frame()
    await opening.feed.put(first)
    await opening.feed.put(None)
    await opening.feed.put(second)
    await opening.feed.put(None)
    await opening._task
    assert opening.calls == [LINE, second_line]
    assert await _frames(opening.audio_for(LINE)) == [first]
    assert await _frames(opening.audio_for(second_line)) == [second]
    await opening.aclose()


async def test_a_part_not_synthesized_before_close_is_said_as_usual():
    opening = _Opening()
    opening.prepare([LINE, "Calling about your order."])
    await opening.feed.put(_frame())
    await asyncio.sleep(0)
    await opening.aclose()
    # Never waits on a synthesis that was stopped.
    assert opening.audio_for("Calling about your order.") is None


async def test_an_opening_in_parts_synthesizes_every_part_before_it_plays(
    monkeypatch: pytest.MonkeyPatch,
):
    """LiveKit synthesizes a say only when it plays: the greeting prepares
    the later parts itself, so no pause comes between them."""
    import hailhq.voicebot.agent as agent_mod

    made: list = []

    class Prepared:
        def __init__(self, _session, _agent):
            self.lines: list[str] = []
            self.asked: list[str] = []
            self.closed = False
            self.cut_short: set[str] = set()
            made.append(self)

        def prepare(self, lines):
            self.lines = lines

        def audio_for(self, text):
            self.asked.append(text)

        async def aclose(self):
            self.closed = True

    class Session(FakeAnnouncingSession):
        tts = object()
        current_agent = None

    monkeypatch.setattr(agent_mod, "OpeningAudio", Prepared)
    session = Session()
    metadata = {"recording_notice": True, "first_message": "Calling about your order."}
    await speak_greeting(session, metadata)
    parts = opening_parts(metadata, None)
    assert len(parts) == 2
    (opening,) = made
    assert opening.lines == opening.asked == [text for text, _ in parts]
    assert session.say_calls == parts
    assert opening.closed

    # One part: said as usual.
    made.clear()
    await speak_greeting(Session(), {"first_message": "Calling about your order."})
    assert made == []


class _Speaker(io.AudioOutput):
    """Plays every frame at once."""

    def __init__(self) -> None:
        super().__init__(
            label="test", capabilities=io.AudioOutputCapabilities(pause=False)
        )
        self._played = 0.0

    async def capture_frame(self, frame) -> None:
        await super().capture_frame(frame)
        self._played += frame.duration

    def flush(self) -> None:
        super().flush()
        if self._played:
            self.on_playback_finished(playback_position=self._played, interrupted=False)
            self._played = 0.0

    def clear_buffer(self) -> None:
        self._played = 0.0


@pytest.mark.parametrize("fails, whole", [(0, True), (100, False)])
async def test_a_notice_whose_voice_failed_was_not_said(fails, whole):
    """A real session: LiveKit ends the say of a failed voice like any other,
    so say_recording_notice has to find the failure itself."""
    async with AgentSession(tts=_Voice(fails=fails)) as session:
        session.output.audio = _Speaker()
        await session.start(agent=SpeechSanitizingAgent(instructions="test"))
        async with asyncio.timeout(30):
            assert await say_recording_notice(session, "en") is whole
