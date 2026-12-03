"""Short speech over the agent is dropped; insisting passes. No word lists."""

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


def test_short_words_whose_text_arrives_early_add_up_when_the_last_one_ends():
    # Each text arrives before the VAD reports the end of its sound, so no
    # verdict sees the full length.
    speech = SpeechLength()
    now = 0.0
    insists = []
    for _ in range(3):
        speech.on_state("speaking", now, agent_speaking=True)
        assert speech.verdict(now + 0.3 + 0.2) == "drop"  # text, 0.2 s late
        now += 0.3 + VAD_SILENCE_SECONDS
        insists.append(speech.on_state("listening", now))
        now += 0.2
    assert insists == [False, False, True]
    # The next text passes, with the dropped words before it.
    assert speech.verdict(now) == "insist"


def test_sound_without_text_never_insists_at_its_end():
    speech = SpeechLength()
    end = 0.0
    for _ in range(4):
        speech.on_state("speaking", end + 0.2, agent_speaking=True)
        end = end + 0.2 + 0.5 + VAD_SILENCE_SECONDS
        assert speech.on_state("listening", end) is False


def test_one_short_word_does_not_insist_at_its_end():
    speech = SpeechLength()
    speech.on_state("speaking", 0.0, agent_speaking=True)
    assert speech.verdict(0.5) == "drop"
    assert speech.on_state("listening", 0.3 + VAD_SILENCE_SECONDS) is False


def test_speech_into_a_silence_does_not_insist_at_its_end():
    speech = SpeechLength()
    spoke(speech, 0.0, 0.5)
    assert speech.verdict(1.1) == "drop"
    speech.on_state("speaking", 1.5, agent_speaking=False)
    assert speech.on_state("listening", 1.5 + 0.9 + VAD_SILENCE_SECONDS) is False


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
