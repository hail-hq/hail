"""A noisy VAD cannot keep a conversation stalled forever."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.core.prompts import UNCLEAR_LINE_INSTRUCTIONS
from hailhq.voicebot.recovery import (
    MAX_UNCLEAR_NOTICES,
    WORDLESS_GRACE_SECONDS,
    WORDLESS_ONGOING_SECONDS,
    WORDLESS_SECONDS,
    ConversationRecovery,
)
from hailhq.voicebot.short_speech import VAD_SILENCE_SECONDS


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


# --- sound without words is told early --------------------------------------


def sound(session, now, start, seconds=WORDLESS_SECONDS + 0.2):
    """One stretch of sound; its end is reported after the VAD's silence wait."""
    now[0] = start
    session.emit("user_state_changed", new_state="speaking")
    now[0] = start + seconds + VAD_SILENCE_SECONDS
    session.emit("user_state_changed", new_state="listening")
    return now[0]


def notices(session):
    return [
        c
        for c in session.generate_reply.call_args_list
        if c.kwargs["instructions"] == UNCLEAR_LINE_INSTRUCTIONS
    ]


async def test_two_stretches_of_sound_without_words_are_told(recovery):
    watcher, session, now, hangup, _ = recovery
    end = sound(session, now, 1.0)
    now[0] = end + WORDLESS_GRACE_SECONDS
    await watcher.check()
    assert not notices(session)  # once can be a cough
    end = sound(session, now, 6.0)
    now[0] = end + WORDLESS_GRACE_SECONDS - 0.1
    await watcher.check()
    assert not notices(session)  # its transcript may still arrive
    now[0] = end + WORDLESS_GRACE_SECONDS
    await watcher.check()
    assert len(notices(session)) == 1
    assert notices(session)[0].kwargs["tool_choice"] == "none"
    session.clear_user_turn.assert_called_once()
    hangup.assert_not_awaited()


async def test_sound_that_gave_words_is_not_told(recovery):
    watcher, session, now, _, _ = recovery
    for start in (1.0, 6.0, 11.0):
        end = sound(session, now, start)
        # The transcript arrives late, after the sound ended.
        now[0] = end + 0.5
        session.emit("user_input_transcribed", transcript="I said yes", is_final=True)
        now[0] = end + WORDLESS_GRACE_SECONDS
        await watcher.check()
    assert not notices(session)


async def test_short_sounds_and_sound_over_the_agent_are_not_counted(recovery):
    watcher, session, now, _, _ = recovery
    for start in (1.0, 4.0, 7.0):
        end = sound(session, now, start, seconds=0.6)  # a cough
        now[0] = end + WORDLESS_GRACE_SECONDS
        await watcher.check()
    for start in (10.0, 14.0):
        now[0] = start
        session.agent_state = "speaking"
        session.emit("user_state_changed", new_state="speaking")
        session.agent_state = "listening"
        now[0] = start + 3.0
        session.emit("user_state_changed", new_state="listening")
        now[0] = start + 3.0 + WORDLESS_GRACE_SECONDS
        await watcher.check()
    assert not notices(session)


async def test_sound_that_never_stops_is_told_and_the_hang_up_is_not_moved(recovery):
    """A line with only noise: two notices at most, then the stall prompt and
    the hang-up at the same times as without the notices."""
    watcher, session, now, hangup, _ = recovery
    now[0] = 1.0
    session.emit("user_state_changed", new_state="speaking")
    for tick in range(2, 20):
        now[0] = float(tick)
        await watcher.check()
    assert len(notices(session)) == MAX_UNCLEAR_NOTICES
    first = 1.0 + WORDLESS_ONGOING_SECONDS
    assert first <= 8.0
    now[0] = 20.0
    await watcher.check()  # the stall prompt, 20 s after the last progress
    assert session.generate_reply.call_count == MAX_UNCLEAR_NOTICES + 1
    assert session.generate_reply.call_args.kwargs["allow_interruptions"] is False
    for tick in range(21, 40):
        now[0] = float(tick)
        await watcher.check()
    assert len(notices(session)) == MAX_UNCLEAR_NOTICES  # none after the prompt
    hangup.assert_not_awaited()
    now[0] = 40.0
    await watcher.check()
    hangup.assert_awaited_once()


async def test_the_notice_itself_is_not_progress(recovery):
    """The agent speaking the notice does not restart the stall timer."""
    watcher, session, now, _, _ = recovery
    now[0] = 1.0
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 1.0 + WORDLESS_ONGOING_SECONDS
    await watcher.check()
    assert len(notices(session)) == 1
    session.agent_state = "speaking"
    session.emit("agent_state_changed", new_state="speaking")
    now[0] = 10.0
    await watcher.check()
    session.agent_state = "listening"
    session.emit("agent_state_changed", new_state="listening")
    # A later normal reply is progress again.
    now[0] = 12.0
    session.emit("agent_state_changed", new_state="speaking")
    assert watcher._last_progress == 12.0


async def test_no_notice_on_a_phone_menu_or_a_bridged_call(recovery):
    watcher, session, now, _, permitted = recovery
    permitted[0] = False
    now[0] = 1.0
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 1.0 + WORDLESS_ONGOING_SECONDS
    await watcher.check()
    assert not notices(session)
