"""Short speech over the agent is dropped; insisting passes. No word lists."""

import asyncio
from types import SimpleNamespace

from hailhq.voicebot.short_speech import (
    INSIST_SECONDS,
    RECENT_SECONDS,
    VAD_SILENCE_SECONDS,
    SpeechLength,
    drop_short_speech,
)
from livekit.agents.stt import SpeechEventType


def spoke(speech, start, seconds, over_agent=True):
    """One stretch of speech; the end is reported after the VAD's silence wait."""
    speech.on_state("speaking", start, agent_speaking=over_agent)
    end = start + seconds + VAD_SILENCE_SECONDS
    speech.on_state("listening", end)
    return end


def test_a_short_sound_over_the_agent_is_dropped_also_when_its_text_is_late():
    speech = SpeechLength()
    end = spoke(speech, 10.0, 0.6)
    assert speech.verdict(end) == "drop"
    assert speech.verdict(end + 1.0) == "drop"  # the agent may be silent by now
    assert speech.verdict(end + RECENT_SECONDS + 0.1) == "pass"


def test_talking_on_or_repeating_a_word_is_insisting():
    talking = SpeechLength()
    talking.on_state("speaking", 0.0, agent_speaking=True)
    enough = INSIST_SECONDS + VAD_SILENCE_SECONDS
    assert talking.verdict(enough - 0.1) == "drop"
    assert talking.verdict(enough) == "insist"

    repeating = SpeechLength()
    end = 0.0
    for _ in range(3):
        end = spoke(repeating, end + 0.2, 0.4)
    assert repeating.verdict(end) == "insist"


def short_words_with_early_text(speech, count, seconds=0.3):
    """Short words over the agent; each text arrives 0.2 s after its sound,
    before the VAD reports the end. Returns what each stretch end said."""
    now, insists = 0.0, []
    for _ in range(count):
        speech.on_state("speaking", now, agent_speaking=True)
        assert speech.verdict(now + seconds + 0.2) == "drop"
        now += seconds + VAD_SILENCE_SECONDS
        insists.append(speech.on_state("listening", now))
        now += 0.2
    return insists, now


def test_short_words_whose_text_arrives_early_add_up_when_the_last_one_ends():
    speech = SpeechLength()
    insists, now = short_words_with_early_text(speech, 3)
    assert insists == [False, False, True]
    assert speech.verdict(now) == "insist"  # a late text of the same words
    # Over the agent's next reply, one short word is short again.
    speech.on_state("speaking", now + 2.0, agent_speaking=True)
    assert speech.verdict(now + 2.5) == "drop"
    assert speech.on_state("listening", now + 2.3 + VAD_SILENCE_SECONDS) is False


def test_sound_without_text_never_insists_at_its_end():
    speech = SpeechLength()
    end = 0.0
    for _ in range(4):
        speech.on_state("speaking", end + 0.2, agent_speaking=True)
        end = end + 0.2 + 0.5 + VAD_SILENCE_SECONDS
        assert speech.on_state("listening", end) is False


def test_one_short_word_and_a_sound_without_text_do_not_insist():
    speech = SpeechLength()
    insists, now = short_words_with_early_text(speech, 1)
    assert insists == [False]
    speech.on_state("speaking", now, agent_speaking=True)  # a cough, no text
    assert speech.on_state("listening", now + 0.7 + VAD_SILENCE_SECONDS) is False


def test_speech_into_a_silence_does_not_insist_at_its_end():
    speech = SpeechLength()
    insists, now = short_words_with_early_text(speech, 2)
    assert insists == [False, False]
    speech.on_state("speaking", now, agent_speaking=False)
    assert speech.on_state("listening", now + 0.9 + VAD_SILENCE_SECONDS) is False


def test_a_short_word_is_dropped_whenever_its_text_arrives():
    # The text can arrive before the VAD reports the end of the sound.
    speech = SpeechLength()
    speech.on_state("speaking", 0.0, agent_speaking=True)
    assert speech.verdict(0.6 + VAD_SILENCE_SECONDS - 0.1) == "drop"


def test_a_stretch_that_insisted_keeps_passing_and_is_not_counted_again():
    speech = SpeechLength()
    speech.on_state("speaking", 0.0, agent_speaking=True)
    now = INSIST_SECONDS + VAD_SILENCE_SECONDS
    assert speech.verdict(now) == "insist"
    speech.on_state("listening", now + 0.01)
    assert speech.verdict(now + 0.2) == "insist"  # its final transcript
    # A short sound over the agent's next reply is short again.
    assert speech.verdict(spoke(speech, now + 1.0, 0.3)) == "drop"


def test_an_answer_that_runs_on_after_the_agent_stopped_is_kept():
    speech = SpeechLength()
    speech.on_state("speaking", 10.0, agent_speaking=True)
    speech.on_agent_stopped(10.2)
    speech.on_state("listening", 10.5 + VAD_SILENCE_SECONDS)
    assert speech.verdict(11.2) == "insist"


def test_speech_into_a_silence_is_never_dropped():
    speech = SpeechLength()
    assert speech.verdict(0.0) == "pass"  # nothing heard yet
    speech.on_state("speaking", 5.0, agent_speaking=False)
    assert speech.verdict(5.2) == "pass"
    end = 5.4 + VAD_SILENCE_SECONDS
    speech.on_state("listening", end)
    assert speech.verdict(end + 0.5) == "pass"  # a short "yes" in a pause


def event(kind, text=""):
    return SimpleNamespace(type=kind, text=text)


async def run(events, verdicts, times=None):
    verdicts = iter(verdicts)

    async def source():
        for e in events:
            yield e

    clock = iter(times or [0.0] * 20)
    out = drop_short_speech(source(), lambda: next(verdicts), lambda: next(clock))
    return [e async for e in out]


async def test_dropped_first_words_are_passed_on_once_they_insist():
    start = event(SpeechEventType.START_OF_SPEECH)
    no = event(SpeechEventType.FINAL_TRANSCRIPT, "No.")
    interim = event(SpeechEventType.INTERIM_TRANSCRIPT, "That is")
    rest = event(SpeechEventType.FINAL_TRANSCRIPT, "That is the wrong day.")
    out = await run([start, no, interim, rest], ["drop", "drop", "insist"])
    assert out == [start, no, rest]


async def test_dropped_words_are_forgotten_when_the_next_turn_is_unrelated():
    okay = event(SpeechEventType.FINAL_TRANSCRIPT, "Okay.")
    later = event(SpeechEventType.FINAL_TRANSCRIPT, "What time do you open?")
    assert await run([okay, later], ["drop", "pass"]) == [later]


async def test_old_dropped_words_are_not_put_before_a_later_interruption():
    okay = event(SpeechEventType.FINAL_TRANSCRIPT, "Okay.")
    wait = event(SpeechEventType.FINAL_TRANSCRIPT, "Wait, that is the wrong day.")
    times = [0.0, RECENT_SECONDS + 1.0]
    assert await run([okay, wait], ["drop", "insist"], times) == [wait]


async def test_dropped_words_are_passed_on_at_once_when_a_stretch_end_insists():
    insisting = asyncio.Event()
    source: asyncio.Queue = asyncio.Queue()

    async def events():
        while True:
            yield await source.get()

    out = []

    async def consume():
        async for e in drop_short_speech(
            events(), lambda: "drop", lambda: 1.0, insisting
        ):
            out.append(e)

    task = asyncio.create_task(consume())
    wait = event(SpeechEventType.FINAL_TRANSCRIPT, "Wait.")
    stop = event(SpeechEventType.FINAL_TRANSCRIPT, "Stop.")
    source.put_nowait(wait)
    source.put_nowait(event(SpeechEventType.INTERIM_TRANSCRIPT, "St"))
    source.put_nowait(stop)
    await asyncio.sleep(0.01)
    assert out == []  # all dropped so far
    insisting.set()  # no more text comes: the stretch end passes them on
    await asyncio.sleep(0.01)
    assert out == [wait, stop]
    insisting.set()  # nothing is passed on twice
    await asyncio.sleep(0.01)
    assert out == [wait, stop]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_old_dropped_words_are_not_passed_on_at_a_stretch_end():
    insisting = asyncio.Event()
    source: asyncio.Queue = asyncio.Queue()

    async def events():
        while True:
            yield await source.get()

    out = []
    clock = iter([0.0, RECENT_SECONDS + 1.0])

    async def consume():
        async for e in drop_short_speech(
            events(), lambda: "drop", lambda: next(clock), insisting
        ):
            out.append(e)

    task = asyncio.create_task(consume())
    source.put_nowait(event(SpeechEventType.FINAL_TRANSCRIPT, "Okay."))
    await asyncio.sleep(0.01)
    insisting.set()
    await asyncio.sleep(0.01)
    assert out == []
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_an_error_in_the_speech_events_is_raised_and_the_end_is_passed():
    async def broken():
        yield event(SpeechEventType.START_OF_SPEECH)
        raise RuntimeError("stt failed")

    out = []
    try:
        async for e in drop_short_speech(broken(), lambda: "pass"):
            out.append(e)
    except RuntimeError as exc:
        assert str(exc) == "stt failed"
    else:
        raise AssertionError("the error was swallowed")
    assert len(out) == 1
