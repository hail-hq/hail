"""A noisy VAD cannot keep a conversation stalled forever."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import recovery as recovery_mod
from hailhq.voicebot.agent import SpeechSanitizingAgent, speech_text
from hailhq.voicebot.recovery import (
    CANT_HEAR,
    CHECK_SECONDS,
    LOST_SPEECH_MIN_SECONDS,
    LOST_SPEECH_SECONDS,
    MAX_CHECKS,
    MUSIC_CHECK_SECONDS,
    MUSIC_SECONDS,
    NO_ANSWER_GOODBYE,
    NO_INTERIM_CHECK_SECONDS,
    NOT_TO_A_RECORDING,
    STILL_THERE,
    VAD_SILENCE_SECONDS,
    ConversationRecovery,
)
from hailhq.voicebot.tools import END_CALL_GOODBYE
from livekit.agents import Agent, AgentSession

from ._fakes import ScriptedLLM, until


class Line:
    """The speech handle of one agent line. ``played`` ends its playout."""

    def __init__(self, allow_interruptions=True):
        self.allow_interruptions = allow_interruptions
        self.played = asyncio.Event()
        self.played.set()
        self.dropped = False
        self.interrupted = False

    async def wait_for_playout(self):
        await self.played.wait()

    def done(self):
        return self.played.is_set()

    def interrupt(self, *, force=False):
        self.dropped = True
        self.played.set()


class Session:
    def __init__(self):
        self.agent_state = "listening"
        self.handlers = {}
        self.clear_user_turn = Mock()
        self.current_speech = None
        # What the next line does while it plays; None: it is over at once.
        self.hold_playout = False
        self.generate_reply = Mock(side_effect=self._reply)

    def _reply(self, *, allow_interruptions=True, **_kwargs):
        self.current_speech = Line(allow_interruptions)
        if self.hold_playout:
            self.current_speech.played.clear()
        return self.current_speech

    @property
    def said(self):
        return [c.kwargs["instructions"] for c in self.generate_reply.call_args_list]

    def on(self, event):
        def register(callback):
            self.handlers.setdefault(event, []).append(callback)
            return callback

        return register

    def emit(self, event, **kwargs):
        for callback in self.handlers.get(event, []):
            callback(SimpleNamespace(**kwargs))


@pytest.fixture
def recovery():
    session = Session()
    now = [0.0]
    hangup = AsyncMock()
    permitted = [True]
    watcher = ConversationRecovery(
        session,
        on_exhausted=hangup,
        can_recover=lambda: permitted[0],
        clock=lambda: now[0],
    )
    return watcher, session, now, hangup, permitted


async def _stall(watcher, session, now):
    """The line is silent until the next check is due."""
    now[0] += CHECK_SECONDS
    await watcher.check()


async def test_silent_line_gets_every_check_then_a_goodbye_then_ends(recovery):
    watcher, session, now, hangup, _ = recovery
    for number in range(1, MAX_CHECKS + 1):
        now[0] += CHECK_SECONDS - 0.5
        await watcher.check()
        assert len(session.said) == number - 1
        now[0] += 0.5
        await watcher.check()
        assert session.said == [STILL_THERE] * number
        hangup.assert_not_awaited()
    await _stall(watcher, session, now)
    assert session.said == [STILL_THERE] * MAX_CHECKS + [NO_ANSWER_GOODBYE]
    hangup.assert_awaited_once()
    await _stall(watcher, session, now)
    assert len(session.said) == MAX_CHECKS + 1
    hangup.assert_awaited_once()


async def test_continuous_noise_without_words_ends_the_same_way(recovery):
    """VAD energy never counts as progress, and never holds a line back."""
    watcher, session, now, hangup, _ = recovery
    session.emit("user_state_changed", new_state="speaking")
    now[0] += MUSIC_CHECK_SECONDS
    for _ in range(MAX_CHECKS + 1):
        await watcher.check()
        # The agent's own line ends; the noise goes on under it.
        _agent_asks(session, now, now[0] + 1)
        now[0] += CHECK_SECONDS
    assert session.said == [CANT_HEAR] * MAX_CHECKS + [NO_ANSWER_GOODBYE]
    for call in session.generate_reply.call_args_list:
        assert call.kwargs["allow_interruptions"] is False
        assert call.kwargs["tool_choice"] == "none"
    hangup.assert_awaited_once()


async def _goodbye_playing(watcher, session, now):
    """Run every check; return the check() whose goodbye now plays."""
    for _ in range(MAX_CHECKS):
        await _stall(watcher, session, now)
    return await _last_goodbye(watcher, session, now)


async def _last_goodbye(watcher, session, now):
    session.hold_playout = True
    now[0] += CHECK_SECONDS
    ending = asyncio.create_task(watcher.check())
    await until(lambda: session.said[-1] == NO_ANSWER_GOODBYE)
    session.emit("agent_state_changed", new_state="speaking")
    return ending


async def test_hangs_up_only_after_the_goodbye_has_played(recovery):
    watcher, session, now, hangup, _ = recovery
    ending = await _goodbye_playing(watcher, session, now)
    await asyncio.sleep(0.01)
    hangup.assert_not_awaited()
    session.current_speech.played.set()
    await ending
    hangup.assert_awaited_once()


async def test_words_over_the_goodbye_keep_the_call(recovery):
    watcher, session, now, hangup, _ = recovery
    ending = await _goodbye_playing(watcher, session, now)
    # LiveKit drops what is said over a line that cannot be interrupted.
    assert session.current_speech.allow_interruptions is True
    now[0] += 1
    session.emit("user_input_transcribed", transcript="I am here", is_final=True)
    session.current_speech.played.set()
    await ending
    hangup.assert_not_awaited()
    # The count starts again.
    session.hold_playout = False
    await _stall(watcher, session, now)
    assert session.said[-1] == STILL_THERE


async def test_a_short_word_over_the_goodbye_is_heard(recovery):
    """A "yes?" said over the agent is dropped, except over the goodbye that
    ends the call."""
    watcher, session, now, _, _ = recovery
    agent = SpeechSanitizingAgent(instructions="test")
    agent.recovery = watcher
    agent.speech_length = Mock(verdict=Mock(return_value="drop"))
    assert agent._short_speech_verdict() == "drop"
    ending = await _goodbye_playing(watcher, session, now)
    assert agent._short_speech_verdict() == "pass"
    session.current_speech.played.set()
    await ending
    assert agent._short_speech_verdict() == "drop"


async def test_words_over_the_goodbye_never_wait_for_a_reply(recovery):
    """Words that would wait for a reply being written pass during the
    goodbye that ends the call: they keep it open."""
    watcher, session, now, _, _ = recovery
    agent = SpeechSanitizingAgent(instructions="test")
    agent.recovery = watcher
    agent.speech_length = Mock(verdict=Mock(return_value="wait"))
    assert agent._short_speech_verdict() == "wait"
    ending = await _goodbye_playing(watcher, session, now)
    assert agent._short_speech_verdict() == "pass"
    session.current_speech.played.set()
    await ending


def test_words_while_a_held_tool_runs_never_wait(monkeypatch):
    """LiveKit says "thinking" while a held tool runs: no reply is written
    then, so words pass and get their short answer while it works."""
    agent = SpeechSanitizingAgent(instructions="test")
    agent.speech_length = Mock(verdict=Mock(return_value="wait"))
    assert agent._short_speech_verdict() == "wait"
    agent._activity = SimpleNamespace(session=object())
    monkeypatch.setattr(agent_mod, "still_working", lambda _session: True)
    assert agent._short_speech_verdict() == "pass"
    monkeypatch.setattr(agent_mod, "still_working", lambda _session: False)
    assert agent._short_speech_verdict() == "wait"


async def test_short_words_are_dropped_again_when_the_call_goes_on(recovery):
    watcher, session, now, hangup, _ = recovery
    ending = await _goodbye_playing(watcher, session, now)
    assert watcher.saying_goodbye
    session.emit("user_input_transcribed", transcript="Yes?", is_final=True)
    session.current_speech.played.set()
    await ending
    hangup.assert_not_awaited()
    assert not watcher.saying_goodbye


@pytest.mark.parametrize("line", [NO_ANSWER_GOODBYE, END_CALL_GOODBYE])
def test_no_goodbye_is_left_on_a_recording(line):
    assert line.endswith(NOT_TO_A_RECORDING)
    assert speech_text("...") == ""


async def test_a_voice_heard_during_the_goodbye_gets_one_more_check(recovery):
    """Their words were lost (speech-to-text gets no audio before the goodbye
    plays): ask once more, but a noisy line cannot keep the call open."""
    watcher, session, now, hangup, _ = recovery
    ending = await _goodbye_playing(watcher, session, now)
    _speak(session, now, now[0] + 0.5, now[0] + 2)
    session.current_speech.played.set()
    await ending
    hangup.assert_not_awaited()
    session.hold_playout = False
    now[0] += recovery_mod.GAP_SECONDS + 0.1
    await watcher.check()
    assert session.said[-1] == CANT_HEAR
    # Noise again, still no words: this time the call ends.
    ending = await _last_goodbye(watcher, session, now)
    _speak(session, now, now[0] + 0.5, now[0] + 2)
    session.current_speech.played.set()
    await ending
    hangup.assert_awaited_once()


async def test_that_check_comes_at_once_without_interim_words():
    """Speech-to-text without interim words has a longer wait: over too."""
    session = Session()
    session.stt = SimpleNamespace(capabilities=SimpleNamespace(interim_results=False))
    now = [0.0]
    hangup = AsyncMock()
    watcher = ConversationRecovery(
        session, on_exhausted=hangup, can_recover=lambda: True, clock=lambda: now[0]
    )
    ending = await _goodbye_playing(watcher, session, now)
    _speak(session, now, now[0] + 0.5, now[0] + 2)
    session.current_speech.played.set()
    await ending
    session.hold_playout = False
    now[0] += recovery_mod.GAP_SECONDS + 0.1
    await watcher.check()
    assert session.said[-1] == CANT_HEAR
    hangup.assert_not_awaited()


async def test_noise_that_was_there_before_the_goodbye_does_not_keep_the_call(
    recovery,
):
    watcher, session, now, hangup, _ = recovery
    session.emit("user_state_changed", new_state="speaking")
    now[0] += MUSIC_CHECK_SECONDS
    ending = await _goodbye_playing(watcher, session, now)
    session.emit("user_state_changed", new_state="listening")
    session.emit("user_state_changed", new_state="speaking")
    session.current_speech.played.set()
    await ending
    hangup.assert_awaited_once()


async def test_another_line_playing_does_not_open_the_goodbye(recovery):
    """The time-limit line plays first: the goodbye still waits its turn and
    must not be held back by noise."""
    watcher, session, now, _, _ = recovery
    for _ in range(MAX_CHECKS):
        await _stall(watcher, session, now)
    session.hold_playout = True
    now[0] += CHECK_SECONDS
    ending = asyncio.create_task(watcher.check())
    await until(lambda: session.said[-1] == NO_ANSWER_GOODBYE)
    goodbye, session.current_speech = session.current_speech, Line()
    session.emit("agent_state_changed", new_state="speaking")
    assert goodbye.allow_interruptions is False
    goodbye.played.set()
    await ending


async def test_a_pickup_or_hold_during_the_goodbye_keeps_the_call(recovery):
    watcher, session, now, hangup, permitted = recovery
    ending = await _goodbye_playing(watcher, session, now)
    permitted[0] = False
    session.current_speech.played.set()
    await ending
    hangup.assert_not_awaited()


async def test_a_goodbye_that_never_plays_does_not_keep_the_call_open(
    recovery, monkeypatch
):
    monkeypatch.setattr(recovery_mod, "GOODBYE_SECONDS", 0.05)
    watcher, session, now, hangup, _ = recovery
    ending = await _goodbye_playing(watcher, session, now)
    await ending
    assert session.current_speech.dropped
    hangup.assert_awaited_once()


async def test_a_goodbye_that_cannot_be_said_still_ends_the_call(recovery):
    watcher, session, now, hangup, _ = recovery
    for _ in range(MAX_CHECKS):
        await _stall(watcher, session, now)
    session.generate_reply.side_effect = RuntimeError("session closed")
    await _stall(watcher, session, now)
    hangup.assert_awaited_once()


async def test_the_next_check_counts_from_the_end_of_the_last_line(recovery):
    watcher, session, now, _, _ = recovery
    await _stall(watcher, session, now)
    _agent_asks(session, now, now[0] + 3)  # that check's line took 3 s
    now[0] += CHECK_SECONDS - 0.5
    await watcher.check()
    assert len(session.said) == 1
    now[0] += 0.5
    await watcher.check()
    assert len(session.said) == 2


async def test_interim_transcription_protects_long_utterances(recovery):
    watcher, session, now, hangup, _ = recovery
    for tick in range(10, 100, 10):
        now[0] = tick
        session.emit(
            "user_input_transcribed", transcript="still speaking", is_final=False
        )
        await watcher.check()
    session.generate_reply.assert_not_called()
    hangup.assert_not_awaited()


async def test_transcription_after_recovery_rearms_the_budget(recovery):
    watcher, session, now, hangup, _ = recovery
    for _ in range(MAX_CHECKS):
        await _stall(watcher, session, now)
    now[0] += 1
    session.emit("user_input_transcribed", transcript="Hello?", is_final=True)
    for _ in range(MAX_CHECKS):
        await _stall(watcher, session, now)
    assert NO_ANSWER_GOODBYE not in session.said
    hangup.assert_not_awaited()
    await _stall(watcher, session, now)
    hangup.assert_awaited_once()


async def test_interim_words_put_the_next_check_off_without_a_new_count(recovery):
    watcher, session, now, hangup, _ = recovery
    for _ in range(MAX_CHECKS):
        await _stall(watcher, session, now)
    now[0] += CHECK_SECONDS - 1
    session.emit("user_input_transcribed", transcript="partial speech", is_final=False)
    now[0] += CHECK_SECONDS - 1
    await watcher.check()
    assert len(session.said) == MAX_CHECKS
    now[0] += 1
    await watcher.check()
    assert session.said[-1] == NO_ANSWER_GOODBYE
    hangup.assert_awaited_once()


@pytest.mark.parametrize("state", ["speaking", "thinking"])
async def test_does_not_interrupt_agent_speech_or_tools(recovery, state):
    watcher, session, now, hangup, _ = recovery
    session.agent_state = state
    now[0] = 60
    await watcher.check()
    session.generate_reply.assert_not_called()
    hangup.assert_not_awaited()


async def test_disabled_during_ivr_handover_or_shutdown(recovery):
    watcher, session, now, hangup, permitted = recovery
    permitted[0] = False
    now[0] = 60
    await watcher.check()
    session.generate_reply.assert_not_called()
    hangup.assert_not_awaited()


async def test_empty_transcripts_do_not_mask_a_stall(recovery):
    watcher, session, now, _, _ = recovery
    now[0] = 21
    session.emit("user_input_transcribed", transcript="  ", is_final=True)
    await watcher.check()
    session.generate_reply.assert_called_once()


async def test_audio_without_words_asks_them_to_repeat(recovery):
    watcher, session, now, _, _ = recovery
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 20
    await watcher.check()
    assert session.generate_reply.call_args.kwargs["instructions"] == CANT_HEAR


async def test_a_silent_line_asks_whether_they_are_still_there(recovery):
    """Nobody spoke: the agent never asks them to repeat something."""
    watcher, session, now, _, _ = recovery
    # Audio before the agent's last turn does not count.
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_state_changed", new_state="listening")
    session.emit("agent_state_changed", new_state="speaking")
    session.emit("agent_state_changed", new_state="listening")
    now[0] = 20
    await watcher.check()
    assert session.generate_reply.call_args.kwargs["instructions"] == STILL_THERE


async def test_words_that_got_no_reply_ask_them_to_repeat(recovery):
    """They spoke but the agent did not answer (a dropped turn): ask them to
    say it again, not whether they are there."""
    watcher, session, now, _, _ = recovery
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="yes", is_final=True)
    now[0] = 20
    await watcher.check()
    assert session.generate_reply.call_args.kwargs["instructions"] == CANT_HEAR


def _agent_asks(session, now, at):
    now[0] = at
    session.agent_state = "speaking"
    session.emit("agent_state_changed", new_state="speaking")
    session.agent_state = "listening"
    session.emit("agent_state_changed", old_state="speaking", new_state="listening")


def _speak(session, now, start, end):
    now[0] = start
    session.emit("user_state_changed", new_state="speaking")
    now[0] = end
    session.emit("user_state_changed", new_state="listening")


async def test_lost_answer_asks_them_to_repeat_soon(recovery):
    """They answered and speech-to-text sent no words: ask again in seconds,
    not after the full stall timeout."""
    watcher, session, now, hangup, _ = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 7.0 + LOST_SPEECH_SECONDS - 0.5
    await watcher.check()
    session.generate_reply.assert_not_called()
    now[0] = 7.0 + LOST_SPEECH_SECONDS
    await watcher.check()
    assert session.generate_reply.call_args.kwargs["instructions"] == CANT_HEAR
    assert session.generate_reply.call_args.kwargs["tool_choice"] == "none"
    # A repeat or a late transcript still gets its answer.
    assert "allow_interruptions" not in session.generate_reply.call_args.kwargs
    session.clear_user_turn.assert_not_called()
    hangup.assert_not_awaited()


async def test_lost_answer_prompt_is_not_one_of_the_checks(recovery):
    watcher, session, now, hangup, _ = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 11.0
    await watcher.check()
    assert session.said == [CANT_HEAR]
    for _ in range(MAX_CHECKS):
        await _stall(watcher, session, now)
        hangup.assert_not_awaited()
    assert len(session.said) == 1 + MAX_CHECKS
    await _stall(watcher, session, now)
    assert session.said[-1] == NO_ANSWER_GOODBYE
    hangup.assert_awaited_once()


async def test_a_lost_answer_is_asked_about_before_the_first_check(recovery):
    """The shortest answer that counts, begun a second after the agent."""
    watcher, session, now, _, _ = recovery
    _agent_asks(session, now, 4.0)
    ended = 5.0 + LOST_SPEECH_MIN_SECONDS + VAD_SILENCE_SECONDS + 0.01
    _speak(session, now, 5.0, ended)
    assert ended + LOST_SPEECH_SECONDS < 4.0 + CHECK_SECONDS
    now[0] = ended + LOST_SPEECH_SECONDS + 0.01
    await watcher.check()
    assert session.said == [CANT_HEAR]


async def test_lost_answer_is_asked_once_until_words_come_through(recovery):
    watcher, session, now, _, _ = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 11.0
    await watcher.check()
    # The prompt is an agent turn; the next lost answer is not asked again.
    _agent_asks(session, now, 11.5)
    _speak(session, now, 12.0, 14.0)
    now[0] = 18.0
    await watcher.check()
    assert session.generate_reply.call_count == 1
    session.emit("user_input_transcribed", transcript="sorry", is_final=True)
    _agent_asks(session, now, 18.5)
    _speak(session, now, 19.0, 21.0)
    now[0] = 25.0
    await watcher.check()
    assert session.generate_reply.call_count == 2


async def test_short_sounds_and_worded_speech_are_not_lost(recovery):
    watcher, session, now, _, _ = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 5.3)  # a cough
    _agent_asks(session, now, 5.5)
    # A thinking "hmm": VAD reports its end only after its silence window.
    _speak(session, now, 6.0, 7.2)
    now[0] = 11.0
    await watcher.check()
    session.generate_reply.assert_not_called()
    _agent_asks(session, now, 11.0)
    now[0] = 12.0
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="yes", is_final=False)
    now[0] = 13.0
    session.emit("user_state_changed", new_state="listening")
    now[0] = 18.0
    await watcher.check()
    session.generate_reply.assert_not_called()


@pytest.fixture
def ringing():
    """A handover contact's phone rings: no checks, so only the lost-answer
    prompt can speak."""
    session = Session()
    now = [0.0]
    hangup = AsyncMock()
    watcher = ConversationRecovery(
        session,
        on_exhausted=hangup,
        can_recover=lambda: True,
        is_ringing=lambda: True,
        clock=lambda: now[0],
    )
    return watcher, session, now, hangup


async def test_no_checks_while_a_handover_rings(ringing):
    """The caller hears the phone ring and waits in silence."""
    watcher, session, now, hangup = ringing
    for _ in range(MAX_CHECKS + 2):
        await _stall(watcher, session, now)
    session.generate_reply.assert_not_called()
    hangup.assert_not_awaited()
    # A lost answer is still asked about.
    _agent_asks(session, now, now[0])
    _speak(session, now, now[0] + 1, now[0] + 3)
    now[0] += LOST_SPEECH_SECONDS
    await watcher.check()
    assert session.said == [CANT_HEAR]


async def test_only_the_first_speech_after_the_agent_counts(ringing):
    """A second wordless stretch (music, a TV) is not an answer."""
    watcher, session, now, _ = ringing
    _agent_asks(session, now, 4.0)
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="hold on", is_final=False)
    session.emit("user_state_changed", new_state="listening")
    _speak(session, now, 6.0, 9.0)
    now[0] = 14.0
    await watcher.check()
    session.generate_reply.assert_not_called()


async def test_audio_that_may_be_music_gets_no_check_yet(recovery):
    """Hold music plays from three seconds in: the hold judges it first."""
    watcher, session, now, _, _ = recovery
    now[0] = 3.0
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 3.0 + MUSIC_SECONDS + 1.0
    await watcher.check()
    session.generate_reply.assert_not_called()
    # Nothing took it for music: ask them to repeat.
    now[0] = 3.0 + MUSIC_CHECK_SECONDS
    await watcher.check()
    assert session.said == [CANT_HEAR]


async def test_sounds_that_keep_starting_again_put_a_check_off_only_so_long(
    recovery,
):
    """Short bursts a little more than GAP_SECONDS apart each start a new
    stretch: they may not hold the checks back for good."""
    watcher, session, now, _, _ = recovery
    start = 0.0
    while start < CHECK_SECONDS + MUSIC_CHECK_SECONDS + 5:
        _speak(session, now, start, start + 0.5)
        now[0] = start + 1.0
        await watcher.check()
        start += 0.5 + recovery_mod.GAP_SECONDS + 0.1
    assert session.said == [CANT_HEAR]


async def test_a_short_sound_does_not_put_a_check_off(recovery):
    watcher, session, now, _, _ = recovery
    _speak(session, now, 1.0, 1.5)
    now[0] = CHECK_SECONDS
    await watcher.check()
    assert session.said == [CANT_HEAR]


async def test_wordless_audio_as_long_as_music_is_not_an_answer(ringing):
    watcher, session, now, _ = ringing
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 5.0 + MUSIC_SECONDS + 1)
    now[0] = 5.0 + MUSIC_SECONDS + 1 + LOST_SPEECH_SECONDS
    await watcher.check()
    session.generate_reply.assert_not_called()


async def test_answer_begun_over_the_agent_counts_from_when_it_stopped(recovery):
    watcher, session, now, _, _ = recovery
    session.agent_state = "speaking"
    session.emit("agent_state_changed", new_state="speaking")
    now[0] = 5.0
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 5.1
    session.agent_state = "listening"
    session.emit("agent_state_changed", old_state="speaking", new_state="listening")
    now[0] = 8.0
    session.emit("user_state_changed", new_state="listening")
    now[0] = 12.0
    await watcher.check()
    assert session.generate_reply.call_args.kwargs["instructions"] == CANT_HEAR


async def test_short_word_over_the_agent_is_not_a_lost_answer(recovery):
    """short_speech drops short words said over the agent on purpose."""
    watcher, session, now, _, _ = recovery
    session.agent_state = "speaking"
    session.emit("agent_state_changed", new_state="speaking")
    now[0] = 5.0
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 5.5
    session.agent_state = "listening"
    session.emit("agent_state_changed", old_state="speaking", new_state="listening")
    now[0] = 6.2
    session.emit("user_state_changed", new_state="listening")
    now[0] = 11.0
    await watcher.check()
    session.generate_reply.assert_not_called()


async def test_never_asks_over_a_caller_who_speaks_again(recovery):
    watcher, session, now, _, _ = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 10.5
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 11.5
    await watcher.check()
    session.generate_reply.assert_not_called()


@pytest.mark.parametrize("state", ["speaking", "thinking"])
async def test_agent_turn_clears_a_lost_answer(recovery, state):
    watcher, session, now, _, _ = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    session.emit("agent_state_changed", new_state=state)
    session.emit("agent_state_changed", new_state="listening")
    now[0] = 11.5
    await watcher.check()
    session.generate_reply.assert_not_called()


async def test_lost_answer_waits_while_recovery_is_paused(recovery):
    watcher, session, now, _, permitted = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    permitted[0] = False
    now[0] = 11.0
    await watcher.check()
    permitted[0] = True
    now[0] = 12.0
    await watcher.check()
    session.generate_reply.assert_not_called()


async def test_speech_before_recovery_starts_is_forgotten(recovery, monkeypatch):
    watcher, session, now, _, _ = recovery
    monkeypatch.setattr(watcher, "_run", AsyncMock())
    _agent_asks(session, now, 0.5)
    _speak(session, now, 1.0, 3.0)
    now[0] = 8.0
    watcher.start()
    await watcher.check()
    session.generate_reply.assert_not_called()
    await watcher.aclose()


async def test_agent_turn_that_said_nothing_asks_nothing(recovery):
    watcher, session, now, _, _ = recovery
    now[0] = 4.0
    session.emit("agent_state_changed", new_state="thinking")
    session.emit("agent_state_changed", old_state="thinking", new_state="listening")
    _speak(session, now, 5.0, 7.0)
    now[0] = 11.5
    await watcher.check()
    session.generate_reply.assert_not_called()


async def test_a_phone_menu_gets_no_prompt_and_no_hang_up():
    session = Session()
    now = [0.0]
    menu = [True]
    hangup = AsyncMock()
    watcher = ConversationRecovery(
        session,
        on_exhausted=hangup,
        can_recover=lambda: True,
        is_person=lambda: not menu[0],
        clock=lambda: now[0],
    )
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 11.5
    await watcher.check()
    session.generate_reply.assert_not_called()
    for _ in range(MAX_CHECKS + 2):
        await _stall(watcher, session, now)
    session.generate_reply.assert_not_called()
    hangup.assert_not_awaited()
    # A person answers: the silence counts from here.
    menu[0] = False
    now[0] += CHECK_SECONDS - 0.5
    await watcher.check()
    session.generate_reply.assert_not_called()
    now[0] += 0.5
    await watcher.check()
    assert session.said == [STILL_THERE]


async def test_stt_without_interim_words_keeps_the_full_wait():
    session = Session()
    session.stt = SimpleNamespace(capabilities=SimpleNamespace(interim_results=False))
    now = [0.0]
    watcher = ConversationRecovery(
        session,
        on_exhausted=AsyncMock(),
        can_recover=lambda: True,
        clock=lambda: now[0],
    )
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 11.5
    await watcher.check()
    session.generate_reply.assert_not_called()
    now[0] = 4.0 + NO_INTERIM_CHECK_SECONDS - 0.5
    await watcher.check()
    session.generate_reply.assert_not_called()
    now[0] = 4.0 + NO_INTERIM_CHECK_SECONDS
    await watcher.check()
    assert session.said == [CANT_HEAR]
    # Nobody made a sound since: no long answer to wait for.
    now[0] += CHECK_SECONDS
    await watcher.check()
    assert session.said == [CANT_HEAR, STILL_THERE]


async def test_checks_then_goodbye_then_hang_up_on_a_real_session():
    """LiveKit's own session: the goodbye can be talked over once it plays,
    and the line drops only after it."""
    steps = [("text", "Still there?")] * MAX_CHECKS + [("text", "Goodbye.")]
    log = []

    async def hangup():
        log.append("HANG UP")

    async with AgentSession(llm=ScriptedLLM(steps)) as session:
        now = [0.0]
        watcher = ConversationRecovery(
            session,
            on_exhausted=hangup,
            can_recover=lambda: True,
            clock=lambda: now[0],
        )

        @session.on("agent_state_changed")
        def _state(ev):
            if ev.new_state == "speaking":
                log.append(session.current_speech.allow_interruptions)

        @session.on("conversation_item_added")
        def _added(ev):
            if getattr(ev.item, "role", None) == "assistant":
                log.append(ev.item.text_content)

        await session.start(agent=Agent(instructions="test"))
        for _ in range(MAX_CHECKS + 1):
            now[0] += CHECK_SECONDS
            await watcher.check()
            if session.current_speech is not None:
                await session.current_speech
        await watcher.aclose()
    assert log == [False, "Still there?"] * MAX_CHECKS + [True, "Goodbye.", "HANG UP"]


async def test_a_text_sent_during_the_call_starts_the_count_again():
    """The text watcher hands it over as a user message, with no transcript."""
    hangup = AsyncMock()
    async with AgentSession(llm=ScriptedLLM([("text", "Okay.")] * 9)) as session:
        now = [0.0]
        watcher = ConversationRecovery(
            session,
            on_exhausted=hangup,
            can_recover=lambda: True,
            clock=lambda: now[0],
        )
        await session.start(agent=Agent(instructions="test"))

        async def stall():
            now[0] += CHECK_SECONDS
            await watcher.check()
            if session.current_speech is not None:
                await session.current_speech

        for _ in range(MAX_CHECKS):
            await stall()
        await session.generate_reply(user_input="[text] 12 Main Street")
        for _ in range(MAX_CHECKS):
            await stall()
        hangup.assert_not_awaited()
        await stall()
        hangup.assert_awaited_once()
        await watcher.aclose()
