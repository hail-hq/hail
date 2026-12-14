"""A noisy VAD cannot keep a conversation stalled forever."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.voicebot.recovery import (
    CANT_HEAR,
    LOST_SPEECH_SECONDS,
    MUSIC_SECONDS,
    STILL_THERE,
    ConversationRecovery,
)


class Session:
    def __init__(self):
        self.agent_state = "listening"
        self.handlers = {}
        self.clear_user_turn = Mock()
        self.generate_reply = Mock()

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


async def test_continuous_vad_without_transcription_gets_one_recovery_then_ends(
    recovery,
):
    watcher, session, now, hangup, _ = recovery
    now[0] = 19
    await watcher.check()
    session.generate_reply.assert_not_called()
    now[0] = 20
    session.emit("user_state_changed", new_state="speaking")
    await watcher.check()
    session.clear_user_turn.assert_called_once()
    session.generate_reply.assert_called_once()
    assert session.generate_reply.call_args.kwargs["allow_interruptions"] is False
    assert session.generate_reply.call_args.kwargs["tool_choice"] == "none"
    hangup.assert_not_awaited()
    now[0] = 42
    await watcher.check()
    hangup.assert_awaited_once()
    await watcher.check()
    hangup.assert_awaited_once()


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
    now[0] = 21
    await watcher.check()
    now[0] = 30
    session.emit("user_input_transcribed", transcript="Hello?", is_final=True)
    now[0] = 51
    await watcher.check()
    assert session.generate_reply.call_count == 2
    hangup.assert_not_awaited()


async def test_interim_after_recovery_extends_listening_without_another_prompt(
    recovery,
):
    watcher, session, now, hangup, _ = recovery
    now[0] = 20
    await watcher.check()
    now[0] = 30
    session.emit("user_input_transcribed", transcript="partial speech", is_final=False)
    now[0] = 49
    await watcher.check()
    hangup.assert_not_awaited()
    session.generate_reply.assert_called_once()
    now[0] = 50
    await watcher.check()
    hangup.assert_awaited_once()
    session.generate_reply.assert_called_once()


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


async def test_lost_answer_prompt_does_not_end_the_call_sooner(recovery):
    watcher, session, now, hangup, _ = recovery
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 11.0
    await watcher.check()
    assert session.generate_reply.call_count == 1
    # The full stall budget runs from the lost-answer prompt: one recovery
    # prompt, then the end.
    now[0] = 31.0
    await watcher.check()
    assert session.generate_reply.call_count == 2
    hangup.assert_not_awaited()
    now[0] = 51.0
    await watcher.check()
    hangup.assert_awaited_once()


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


async def test_only_the_first_speech_after_the_agent_counts(recovery):
    """A second wordless stretch (music, a TV) is not an answer."""
    watcher, session, now, _, _ = recovery
    _agent_asks(session, now, 4.0)
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="hold on", is_final=False)
    session.emit("user_state_changed", new_state="listening")
    _speak(session, now, 6.0, 9.0)
    now[0] = 14.0
    await watcher.check()
    session.generate_reply.assert_not_called()


async def test_wordless_audio_as_long_as_music_is_not_an_answer(recovery):
    watcher, session, now, _, _ = recovery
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


async def test_phone_menu_audio_is_never_a_lost_answer():
    session = Session()
    now = [0.0]
    menu = [True]
    watcher = ConversationRecovery(
        session,
        on_exhausted=AsyncMock(),
        can_recover=lambda: True,
        is_person=lambda: not menu[0],
        clock=lambda: now[0],
    )
    _agent_asks(session, now, 4.0)
    _speak(session, now, 5.0, 7.0)
    now[0] = 11.5
    await watcher.check()
    session.generate_reply.assert_not_called()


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
