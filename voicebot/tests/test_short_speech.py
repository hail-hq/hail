"""Short speech over the agent is dropped; insisting passes. No word lists."""

from types import SimpleNamespace

from hailhq.voicebot.short_speech import (
    HELD_SECONDS,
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


def test_a_second_short_phrase_in_a_row_is_insisting():
    # Each text arrives before the VAD reports the end of its sound, so the
    # lengths alone never add up to INSIST_SECONDS.
    speech = SpeechLength()
    speech.on_state("speaking", 0.0, agent_speaking=True)
    assert speech.verdict(0.5, phrase=True) == "drop"
    speech.on_state("listening", 0.2 + VAD_SILENCE_SECONDS)
    speech.on_state("speaking", 1.0, agent_speaking=True)
    assert speech.verdict(1.3) == "drop"  # text that is still changing
    assert speech.verdict(1.6, phrase=True) == "insist"
    assert speech.verdict(1.7) == "insist"  # the rest of what they say


def test_two_short_phrases_far_apart_are_both_dropped():
    speech = SpeechLength()
    first = spoke(speech, 0.0, 0.3)
    assert speech.verdict(first, phrase=True) == "drop"
    second = spoke(speech, first + RECENT_SECONDS + 1.0, 0.3)
    assert speech.verdict(second, phrase=True) == "drop"


def test_a_short_phrase_does_not_count_against_the_next_reply():
    speech = SpeechLength()
    first = spoke(speech, 0.0, 0.2)
    assert speech.verdict(first, phrase=True) == "drop"
    second = spoke(speech, first + 0.2, 0.2)
    assert speech.verdict(second, phrase=True) == "insist"
    # The agent stopped and answers; one short sound over that is short again.
    speech.on_agent_stopped(second + 0.1)
    third = spoke(speech, second + 1.0, 0.2)
    assert speech.verdict(third, phrase=True) == "drop"


async def test_the_filter_tells_the_verdict_which_text_is_a_finished_phrase():
    seen = []

    async def source():
        yield event(SpeechEventType.INTERIM_TRANSCRIPT, "I got")
        yield event(SpeechEventType.FINAL_TRANSCRIPT, "I got it.")
        yield event(SpeechEventType.FINAL_TRANSCRIPT, " ")  # no words

    def verdict(phrase):
        seen.append(phrase)
        return "pass"

    assert len([e async for e in drop_short_speech(source(), verdict)]) == 3
    assert seen == [False, True, False]


def test_several_transcripts_of_one_stretch_count_as_one_phrase():
    speech = SpeechLength()
    speech.on_state("speaking", 0.0, agent_speaking=True)
    assert speech.verdict(0.5, phrase=True) == "drop"
    assert speech.verdict(0.7, phrase=True) == "drop"
    speech.on_state("listening", 0.3 + VAD_SILENCE_SECONDS)
    assert speech.verdict(1.0, phrase=True) == "drop"  # its last, late text


def test_a_short_phrase_is_forgotten_after_a_turn_into_a_silence():
    speech = SpeechLength()
    end = spoke(speech, 0.0, 0.3)
    assert speech.verdict(end, phrase=True) == "drop"
    speech.on_agent_stopped(end + 0.1)
    asked = spoke(speech, end + 0.2, 0.9, over_agent=False)
    assert speech.verdict(asked, phrase=True) == "pass"
    # One short sound over the answer is one short sound.
    over_answer = spoke(speech, asked + 0.5, 0.3)
    assert speech.verdict(over_answer, phrase=True) == "drop"


def test_short_phrases_over_two_replies_do_not_add_up():
    speech = SpeechLength()
    first = spoke(speech, 0.0, 0.3)
    assert speech.verdict(first, phrase=True) == "drop"
    speech.on_agent_stopped(first + 0.2)  # that reply ended
    second = spoke(speech, first + 0.8, 0.3)  # over the next reply
    assert speech.verdict(second, phrase=True) == "drop"


def test_a_late_transcript_does_not_move_the_window():
    speech = SpeechLength()
    first = spoke(speech, 0.0, 0.3)
    # The first text arrives late; the second stretch starts more than
    # RECENT_SECONDS after the first one started.
    assert speech.verdict(first + 1.5, phrase=True) == "drop"
    second = spoke(speech, RECENT_SECONDS + 0.5, 0.3)
    assert speech.verdict(second, phrase=True) == "drop"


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
    return SimpleNamespace(type=kind, alternatives=[SimpleNamespace(text=text)])


async def run(events, verdicts, times=None):
    verdicts = iter(verdicts)

    async def source():
        for e in events:
            yield e

    clock = iter(times or [0.0] * 20)
    out = drop_short_speech(
        source(), lambda phrase: next(verdicts), lambda: next(clock)
    )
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
    times = [0.0, HELD_SECONDS + 1.0]
    assert await run([okay, wait], ["drop", "insist"], times) == [wait]
