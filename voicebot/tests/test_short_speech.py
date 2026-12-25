"""Short speech over the agent is dropped; insisting passes. No word lists."""

import asyncio
from types import SimpleNamespace

import pytest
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
    out = drop_short_speech(
        source(), lambda final=False: next(verdicts), lambda: next(clock)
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
    times = [0.0, RECENT_SECONDS + 1.0]
    assert await run([okay, wait], ["drop", "insist"], times) == [wait]


# While the agent writes a reply ("thinking"), the first words said stop it
# once, so it is written again with them; later words wait for it.


def stopped_once(speech, at=0.0):
    """A reply was being written and the caller's words threw it away
    before any of it played; the next one is being written now."""
    speech.on_agent_state("listening", "thinking", at)
    speech.on_state("speaking", at + 0.1)
    assert speech.verdict(at + 0.2, final=True) == "insist"
    speech.on_state("listening", at + 0.2 + VAD_SILENCE_SECONDS)
    speech.on_agent_state("thinking", "thinking", at + 0.3)
    return at + 1.0


# The same as replay steps.
def stop_steps(at=0.0, words="Sorry, one thing"):
    return [
        (at, ("on_agent_state", "listening", "thinking")),
        (at + 0.1, ("on_state", "speaking")),
        (at + 0.2, final(words)),
        (at + 0.2 + VAD_SILENCE_SECONDS, ("on_state", "listening")),
        (at + 0.8, ("on_agent_state", "thinking", "thinking")),
    ]


def test_a_short_word_while_the_agent_writes_stops_it_once_then_waits():
    speech = SpeechLength()
    speech.on_state("speaking", 10.0, agent_speaking=False)
    speech.on_agent_state("listening", "thinking", 10.05)
    # Its text arrives while the reply is written: the reply is written
    # again with it, however short, once the text is final.
    assert speech.verdict(10.3) == "wait"
    assert speech.verdict(10.4, final=True) == "insist"
    speech.on_state("listening", 10.4 + VAD_SILENCE_SECONDS)
    speech.on_agent_state("thinking", "thinking", 11.0)
    # The next one is not stopped: short words wait for it.
    speech.on_state("speaking", 11.1, agent_speaking=False)
    assert speech.verdict(11.3, final=True) == "wait"
    speech.on_state("listening", 11.3 + VAD_SILENCE_SECONDS)
    speech.on_agent_state("thinking", "speaking", 12.0)
    speech.on_agent_state("speaking", "listening", 13.0)
    # Once the reply played, new words pass again.
    assert speech.verdict(spoke(speech, 14.0, 0.3, over_agent=False)) == "pass"


def test_speech_that_insists_stops_the_reply_being_written_once():
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_state("speaking", 0.5)
    assert speech.verdict(0.5 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"
    speech.on_state("listening", 3.0)
    # That reply was thrown away before a word of it played.
    speech.on_agent_state("thinking", "listening", 3.1)
    speech.on_agent_state("listening", "thinking", 3.2)
    # Now even long speech waits for the next reply to play.
    speech.on_state("speaking", 3.5)
    assert speech.verdict(3.5 + 2 * INSIST_SECONDS + VAD_SILENCE_SECONDS) == "wait"
    speech.on_state("listening", 6.0)
    speech.on_agent_state("thinking", "speaking", 6.2)
    speech.on_agent_state("speaking", "listening", 8.0)
    speech.on_agent_state("listening", "thinking", 9.0)
    # A reply played in between: long speech may stop the next one again.
    speech.on_state("speaking", 9.5)
    assert speech.verdict(9.5 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"


def test_the_agent_is_free_when_it_stops_writing_or_speaking():
    speech = SpeechLength()
    told: list[str] = []
    stop = speech.when_free(lambda: told.append("free"))
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_agent_state("thinking", "speaking", 1.0)
    assert told == []  # playing: words must not stop it now
    speech.on_agent_state("speaking", "listening", 2.0)
    assert told == ["free"]
    speech.on_agent_state("listening", "thinking", 3.0)
    speech.on_agent_state("thinking", "listening", 3.5)
    assert told == ["free", "free"]
    stop()
    speech.on_agent_state("listening", "thinking", 4.0)
    speech.on_agent_state("thinking", "listening", 4.5)
    assert told == ["free", "free"]


def final(text):
    return event(SpeechEventType.FINAL_TRANSCRIPT, text)


async def replay(speech, steps):
    """Feed the filter as a live call does. Each step is ``(time, what)``:
    ``what`` is an STT event, or ``(method, *args)`` on ``speech`` with
    the time added after ``args`` (a last dict is passed as keywords). Returns the texts that reached the session.
    """
    clock = [0.0]

    async def source():
        for at, what in steps:
            clock[0] = at
            if isinstance(what, tuple):
                method, *args = what
                kwargs = args.pop() if args and isinstance(args[-1], dict) else {}
                getattr(speech, method)(*args, at, **kwargs)
            else:
                yield what
            # Let the filter handle it before the next step, as on a call.
            for _ in range(5):
                await asyncio.sleep(0)

    out = drop_short_speech(
        source(),
        lambda final=False: speech.verdict(clock[0], final=final),
        lambda: clock[0],
        when_free=speech.when_free,
        on_waiting=lambda n: speech.set_words_waiting(n),
        on_passed=speech.words_passed,
    )
    return [(e.text, clock[0]) async for e in out]


# The rule reads only when and how long someone speaks, never what they say:
# any words, in any language, get the same verdict at the same times.
ANY_WORDS = ["Are you there?", "Tuesday works", "Hallo?", "¿Sigues ahí?", "mm"]


@pytest.mark.parametrize("words", ANY_WORDS)
async def test_words_while_the_answer_is_written_are_in_it_and_more_wait(words):
    """The caller asks something, then says a few words while the answer is
    written, and again while it is written a second time. The first words
    stop the answer before any of it played, so it is written with them
    and never answers an older turn. The next words wait for it instead of
    stopping it again, so the caller never waits on a reply that starts
    over with each word, and reach the session after it, marked as said
    before it was heard."""
    speech = SpeechLength()
    steps = [
        (55.6, ("on_state", "speaking")),
        (57.1, ("on_state", "listening")),
        (57.2, final("Can I come in on Friday?")),
        (57.36, ("on_agent_state", "listening", "thinking")),
        (57.67, ("on_state", "speaking")),
        (58.0, final(words)),  # stops the answer, once
        (58.65, ("on_state", "listening")),
        (58.7, ("on_agent_state", "thinking", "thinking")),
        (58.88, ("on_state", "speaking")),
        (59.3, final(words)),  # waits for the answer
        (59.75, ("on_state", "listening")),
        (60.2, ("on_agent_state", "thinking", "speaking")),
        (61.0, ("on_state", "speaking", {"agent_speaking": True})),
        (61.3, final(f"{words} {words}")),  # short, over the answer: dropped
        (61.4, ("on_state", "listening")),
        (69.26, ("on_agent_state", "speaking", "listening")),
    ]
    passed = await replay(speech, steps)
    assert passed == [
        ("Can I come in on Friday?", 57.2),
        (words, 58.0),
        (words, 69.26),
    ]
    # The reply to those last words is checked first: maybe the answer the
    # caller just heard already answers them. Told once.
    assert speech.take_words_after_reply() is True
    assert speech.take_words_after_reply() is False


async def test_words_that_waited_are_passed_before_words_that_follow():
    speech = SpeechLength()
    steps = [
        *stop_steps(),
        (1.1, ("on_state", "speaking")),
        (1.3, final("At three.")),
        (1.9, ("on_state", "listening")),
        (2.0, ("on_agent_state", "thinking", "listening")),
        (2.5, final("Can you also email me?")),
    ]
    assert await replay(speech, steps) == [
        ("Sorry, one thing", 0.2),
        ("At three.", 2.0),
        ("Can you also email me?", 2.5),
    ]
    # No reply played while they waited: nothing to check against.
    assert speech.take_words_after_reply() is False


async def test_waiting_words_stay_while_the_next_reply_is_written():
    speech = SpeechLength()
    steps = [
        *stop_steps(),
        (1.1, ("on_state", "speaking")),
        (1.3, final("Are you there?")),
        (1.9, ("on_state", "listening")),
        # Thrown away and written again before the filter hears it is free:
        # the verdict still says wait, so the words keep waiting.
        (2.0, ("on_agent_state", "thinking", "listening")),
    ]
    speech.when_free(lambda: speech.on_agent_state("listening", "thinking", 2.0))
    assert await replay(speech, steps) == [("Sorry, one thing", 0.2)]


def test_a_reply_with_nothing_to_say_does_not_count_as_thrown_away():
    speech = SpeechLength()
    # A turn the agent stays quiet on: no speech while it was written.
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_agent_state("thinking", "listening", 0.5)
    speech.on_agent_state("listening", "thinking", 1.0)
    # So speech that insists may still stop the next reply.
    speech.on_state("speaking", 1.2)
    assert speech.verdict(1.3 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"


def test_words_that_pass_without_a_reply_played_are_not_checked():
    speech = SpeechLength()
    stopped_once(speech)
    speech.on_state("speaking", 1.1)
    assert speech.verdict(1.2) == "wait"
    speech.set_words_waiting(1)
    speech.on_state("listening", 1.9)
    # The agent stays quiet on this turn: the words that waited heard no
    # reply, so theirs is never skipped.
    speech.on_agent_state("thinking", "listening", 2.0)
    speech.words_passed()
    speech.set_words_waiting(0)
    assert speech.take_words_after_reply() is False


async def test_words_that_waited_pass_when_told_and_the_verdict_allows():
    """A held tool runs (the agent says "thinking"): the agent tells the
    filter, and its verdict passes the words now."""
    speech = SpeechLength()
    held = {"tool": False}
    verdict = speech.verdict

    def agent_verdict(now, final=False):
        result = verdict(now, final=final)
        return "pass" if result == "wait" and held["tool"] else result

    speech.verdict = agent_verdict

    def hold_starts(now):
        held["tool"] = True
        speech.notify_free()

    speech.hold_starts = hold_starts
    steps = [
        *stop_steps(),
        (1.1, ("on_state", "speaking")),
        (1.3, final("Are you there?")),
        (1.9, ("on_state", "listening")),
        (3.0, ("hold_starts",)),
    ]
    assert await replay(speech, steps) == [
        ("Sorry, one thing", 0.2),
        ("Are you there?", 3.0),
    ]


def test_words_said_while_the_agent_writes_still_wait_once_the_reply_plays():
    """Their text can arrive after the reply starts to play: it waits for
    the reply, as if it had arrived while the reply was written."""
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_state("speaking", 0.2)
    speech.on_agent_state("thinking", "speaking", 0.6)
    assert speech.verdict(0.7) == "wait"
    speech.on_state("listening", 1.0)
    assert speech.verdict(1.1) == "wait"
    speech.on_agent_state("speaking", "listening", 3.0)
    assert speech.verdict(3.0) == "pass"


def test_speech_going_on_when_the_reply_is_written_waits_once_it_plays():
    speech = SpeechLength()
    speech.on_state("speaking", 0.0)
    speech.on_agent_state("listening", "thinking", 0.1)
    speech.on_state("listening", 0.6)
    speech.on_agent_state("thinking", "speaking", 0.9)
    assert speech.verdict(1.0) == "wait"


async def test_words_waiting_for_a_goodbye_are_counted_for_end_call():
    """end_call keeps the call open while words wait for the goodbye: the
    count is up while they wait, and 0 once they passed. Their text arrived
    once the goodbye played; they were said while it was written."""
    speech = SpeechLength()
    counts: list[int] = []
    count_words = speech.set_words_waiting

    def record(n):
        counts.append(n)
        count_words(n)

    speech.set_words_waiting = record
    steps = [
        (0.0, ("on_agent_state", "listening", "thinking")),
        (0.1, ("on_state", "speaking")),
        (0.5, ("on_agent_state", "thinking", "speaking")),  # the goodbye
        (0.7, final("No wait")),
        (0.9, ("on_state", "listening")),
        (3.0, ("on_agent_state", "speaking", "listening")),
    ]
    assert await replay(speech, steps) == [("No wait", 3.0)]
    assert counts == [1, 0]
    assert speech.words_waiting == 0


def test_a_reply_is_stopped_only_once_also_with_no_listening_in_between():
    """LiveKit may go from one reply being written straight to the next,
    with no "listening" between them: the second still cannot be stopped."""
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_state("speaking", 0.1)
    assert speech.verdict(0.2 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"
    speech.on_state("listening", 2.0)
    # The next reply is written, the state never left "thinking".
    speech.on_agent_state("thinking", "thinking", 2.1)
    speech.on_state("speaking", 2.2)
    assert speech.verdict(2.3 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "wait"
    # Once a reply plays, speech may stop the next one again.
    speech.on_state("listening", 4.0)
    speech.on_agent_state("thinking", "speaking", 4.1)
    speech.on_agent_state("speaking", "thinking", 5.0)
    speech.on_state("speaking", 5.1)
    assert speech.verdict(5.2 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"


def test_a_late_segment_of_the_turn_being_answered_passes():
    """The STT sends the last piece of the turn after the agent started to
    write its reply: that text is part of the turn and passes."""
    speech = SpeechLength()
    speech.on_state("speaking", 0.0)
    speech.on_state("listening", 0.9)
    speech.on_agent_state("listening", "thinking", 1.2)
    assert speech.verdict(1.3) == "pass"


async def test_words_kept_waiting_by_a_goodbye_are_let_through_by_end_call():
    """end_call keeps the call open for words that waited for the goodbye,
    and lets them through, so the next reply answers them: never skipped
    as answered by the goodbye."""
    speech = SpeechLength()
    speech.end_call_stays_open = lambda _now: speech.release_waiting()
    steps = [
        (0.0, ("on_agent_state", "listening", "thinking")),
        (0.1, ("on_state", "speaking")),
        (0.5, ("on_agent_state", "thinking", "speaking")),  # the goodbye
        (0.7, final("Wait, one more thing")),
        (0.9, ("on_state", "listening")),
        # end_call runs: the state goes back to "thinking", not listening.
        (3.0, ("on_agent_state", "speaking", "thinking")),
        (3.1, ("end_call_stays_open",)),
    ]
    assert await replay(speech, steps) == [("Wait, one more thing", 3.1)]
    assert speech.words_waiting == 0
    assert speech.take_words_after_reply() is False


def test_asking_with_no_speech_heard_does_not_use_up_the_one_stop():
    """A verdict with no speech heard passes the text, and leaves the one
    stop for speech that insists later."""
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    assert speech.verdict(0.1) == "pass"
    speech.on_state("speaking", 0.2)
    assert speech.verdict(0.3 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"


def test_stopping_a_reply_that_plays_does_not_hold_the_next_one():
    """Speech that insists over a reply that already plays stops it like any
    reply: the next reply may still be stopped while it is written."""
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_state("speaking", 0.1)
    speech.on_agent_state("thinking", "speaking", 0.3)
    assert speech.verdict(0.2 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"
    speech.on_state("listening", 3.0)
    speech.on_agent_state("speaking", "listening", 3.0)
    speech.on_agent_state("listening", "thinking", 3.5)
    speech.on_state("speaking", 3.6)
    assert speech.verdict(3.7 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"


def test_speech_while_no_reply_is_written_never_counts_as_a_stop():
    """A held tool runs ("thinking", no reply written): long speech passes
    and the reply after the tool may still be stopped."""
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_state("speaking", 0.1)
    at = 0.2 + INSIST_SECONDS + VAD_SILENCE_SECONDS
    assert speech.verdict(at, replies_wait=False) == "pass"
    speech.on_state("listening", 3.0)
    # The tool ends and its reply is written, with nothing played between.
    speech.on_agent_state("thinking", "thinking", 3.5)
    speech.on_state("speaking", 3.6)
    assert speech.verdict(3.7 + INSIST_SECONDS + VAD_SILENCE_SECONDS) == "insist"


def test_only_final_text_stops_a_reply_being_written_at_once():
    """An interim word may come to nothing (a cough heard as "uh"): it waits.
    The final text stops the reply."""
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_state("speaking", 0.1)
    assert speech.verdict(0.2) == "wait"
    assert speech.verdict(0.3, final=True) == "insist"


def test_short_words_while_a_tool_runs_do_not_stop_it():
    """LiveKit says "thinking" while a tool runs, and cancels it when a turn
    ends: an "okay" waits for the tool's answer; speech that insists stops
    it as before, and is no stop of a reply being written."""
    speech = SpeechLength()
    speech.on_agent_state("listening", "thinking", 0.0)
    speech.on_state("speaking", 0.1)
    assert speech.verdict(0.3, final=True, tool_runs=True) == "wait"
    at = 0.1 + INSIST_SECONDS + VAD_SILENCE_SECONDS
    assert speech.verdict(at, final=True, tool_runs=True) == "insist"
    speech.on_state("listening", at + 0.1)
    # The reply after the tool may still be stopped by short words.
    speech.on_agent_state("thinking", "thinking", at + 0.5)
    speech.on_state("speaking", at + 0.6)
    assert speech.verdict(at + 0.7, final=True) == "insist"


def test_words_said_after_the_reply_join_the_turn_and_it_is_not_skipped():
    """Words that waited pass once the reply played, then the caller speaks
    again before their turn ends ("Hello? Sorry, when do you open?"): that
    turn holds words said after the reply, so it is never skipped as
    already answered. Nor when the caller still speaks as the words pass."""
    speech = SpeechLength()
    stopped_once(speech)
    speech.on_state("speaking", 1.1)
    assert speech.verdict(1.2) == "wait"
    speech.set_words_waiting(1)
    speech.on_state("listening", 1.9)
    speech.on_agent_state("thinking", "speaking", 2.0)
    speech.on_agent_state("speaking", "listening", 4.0)
    speech.words_passed()
    speech.set_words_waiting(0)
    speech.on_state("speaking", 4.2)
    assert speech.take_words_after_reply() is False

    speech = SpeechLength()
    stopped_once(speech)
    speech.on_state("speaking", 1.1)
    speech.set_words_waiting(1)
    speech.on_state("listening", 1.9)
    speech.on_agent_state("thinking", "speaking", 2.0)
    speech.on_state("speaking", 3.9)
    speech.on_agent_state("speaking", "listening", 4.0)
    speech.words_passed()
    speech.set_words_waiting(0)
    assert speech.take_words_after_reply() is False


def test_a_new_exchange_after_a_quiet_turn_may_stop_a_reply_again():
    """A reply was thrown away and the turn after it stayed quiet (nothing
    played). A caller who speaks again a while later starts a new exchange:
    their words may stop the reply being written. Right after the stop,
    they still wait."""
    speech = SpeechLength()
    at = stopped_once(speech)
    speech.on_agent_state("thinking", "listening", at)  # the quiet turn
    speech.on_state("speaking", at + 0.5)
    speech.on_agent_state("listening", "thinking", at + 1.0)
    assert speech.verdict(at + 1.1, final=True) == "wait"
    speech.on_state("listening", at + 1.5)
    speech.on_agent_state("thinking", "listening", at + 2.0)
    later = at + 2.0 + RECENT_SECONDS
    speech.on_state("speaking", later)
    speech.on_agent_state("listening", "thinking", later + 0.5)
    speech.on_state("listening", later + 0.6)
    speech.on_state("speaking", later + 0.8)
    assert speech.verdict(later + 0.9, final=True) == "insist"
