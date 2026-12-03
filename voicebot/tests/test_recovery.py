"""A noisy VAD cannot keep a conversation stalled forever."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.core.prompts import STALL_PROMPT_INSTRUCTIONS, UNCLEAR_LINE_INSTRUCTIONS
from hailhq.voicebot.recovery import (
    MAX_UNCLEAR_NOTICES,
    NOTICE_BEFORE_STALL_SECONDS,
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
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    now[0] = start + seconds + VAD_SILENCE_SECONDS
    session.user_state = "listening"
    session.emit("user_state_changed", new_state="listening")
    return now[0]


def agent(session, state):
    session.agent_state = state
    session.emit("agent_state_changed", new_state=state)


def notices(session):
    return [
        c
        for c in session.generate_reply.call_args_list
        if c.kwargs["instructions"] == UNCLEAR_LINE_INSTRUCTIONS
    ]


async def tick(watcher, session, now, until, step=1.0):
    """Run the once-a-second check up to ``until``. Returns when the first
    notice was asked for."""
    first = None
    while now[0] + step <= until:
        now[0] += step
        await watcher.check()
        if first is None and notices(session):
            first = now[0]
    return first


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
    # No tools, and it cannot be held back by sound that goes on.
    assert notices(session)[0].kwargs["tool_choice"] == "none"
    assert notices(session)[0].kwargs["allow_interruptions"] is False
    hangup.assert_not_awaited()


async def test_bursts_with_short_pauses_are_told(recovery):
    """New sound does not wipe the stretch before it."""
    watcher, session, now, _, _ = recovery
    sound(session, now, 1.0, seconds=2.0)
    end = sound(session, now, 4.0, seconds=2.0)  # 0.45 s after the first ended
    now[0] = end + WORDLESS_GRACE_SECONDS
    await watcher.check()
    assert len(notices(session)) == 1


async def test_sound_that_gave_words_is_not_told(recovery):
    watcher, session, now, _, _ = recovery
    for start in (1.0, 6.0, 11.0):
        end = sound(session, now, start)
        # The transcript arrives late, after the sound ended.
        now[0] = end + 0.5
        session.emit("user_input_transcribed", transcript="I said yes", is_final=True)
        session.emit("conversation_item_added", item=SimpleNamespace(role="user"))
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
        agent(session, "speaking")
        session.emit("user_state_changed", new_state="speaking")
        now[0] = start + 3.0
        session.emit("user_state_changed", new_state="listening")
        agent(session, "listening")
        now[0] = start + 3.0 + WORDLESS_GRACE_SECONDS
        await watcher.check()
    assert not notices(session)


async def test_a_sentence_already_heard_is_never_thrown_away(recovery):
    """Words, then noise that keeps the turn open: no notice clears the turn."""
    watcher, session, now, _, _ = recovery
    now[0] = 1.0
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 2.0
    session.emit("user_input_transcribed", transcript="Tuesday", is_final=True)
    assert await tick(watcher, session, now, 19.0) is None
    session.clear_user_turn.assert_not_called()


async def test_sound_that_never_stops_gets_one_notice_and_the_same_hang_up(recovery):
    """A line with only noise: the notice, then the stall prompt and the
    hang-up at the same times as without it."""
    watcher, session, now, hangup, _ = recovery
    now[0] = 1.0
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    first = await tick(watcher, session, now, 7.0)
    assert first == 1.0 + WORDLESS_ONGOING_SECONDS
    # The agent says it: thinking, speaking, then listening again.
    agent(session, "thinking")
    now[0] = 8.0
    agent(session, "speaking")
    await tick(watcher, session, now, 11.0)
    agent(session, "listening")
    assert watcher._last_progress == 0.0  # the notice is not progress
    await tick(watcher, session, now, 19.0)
    # Too close to the stall prompt for a second notice.
    assert len(notices(session)) == 1
    now[0] = 20.0
    await watcher.check()  # the stall prompt, 20 s after the last progress
    assert session.generate_reply.call_count == 2
    await tick(watcher, session, now, 39.0)
    assert len(notices(session)) == 1  # none after the prompt
    hangup.assert_not_awaited()
    now[0] = 40.0
    await watcher.check()
    hangup.assert_awaited_once()


async def test_noise_that_began_while_the_agent_spoke_is_judged_once_it_is_quiet(
    recovery,
):
    watcher, session, now, _, _ = recovery
    now[0] = 1.0
    agent(session, "speaking")
    now[0] = 2.0
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 5.0
    agent(session, "listening")
    watcher._last_progress = 5.0  # as the check does while the agent speaks
    first = await tick(watcher, session, now, 12.0)
    assert first == 5.0 + WORDLESS_ONGOING_SECONDS


async def test_at_most_two_notices_on_a_call(recovery):
    watcher, session, now, _, _ = recovery
    start = 1.0
    for _ in range(MAX_UNCLEAR_NOTICES + 1):
        sound(session, now, start, seconds=2.0)
        end = sound(session, now, start + 3.0, seconds=2.0)
        now[0] = end + WORDLESS_GRACE_SECONDS
        await watcher.check()
        # They then say something, so the call is not stalled.
        session.emit("user_input_transcribed", transcript="Hello?", is_final=True)
        session.emit("conversation_item_added", item=SimpleNamespace(role="user"))
        start = now[0] + 1.0
    assert len(notices(session)) == MAX_UNCLEAR_NOTICES


async def test_a_notice_that_fails_is_not_counted(recovery):
    watcher, session, now, _, _ = recovery
    session.generate_reply.side_effect = RuntimeError("session closed")
    now[0] = 1.0
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 1.0 + WORDLESS_ONGOING_SECONDS
    await watcher.check()
    assert watcher._notices == 0 and not watcher._telling


async def test_no_notice_on_a_phone_menu_or_a_bridged_call(recovery):
    watcher, session, now, _, permitted = recovery
    permitted[0] = False
    now[0] = 1.0
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 1.0 + WORDLESS_ONGOING_SECONDS
    await watcher.check()
    assert not notices(session)


async def test_the_stall_prompt_waits_until_a_notice_was_answerable(recovery):
    watcher, session, now, _, _ = recovery
    # A notice asked for late, spoken until just before the stall timeout.
    sound(session, now, 4.0, seconds=2.0)
    end = sound(session, now, 7.0, seconds=2.0)
    now[0] = end + WORDLESS_GRACE_SECONDS
    await watcher.check()
    assert len(notices(session)) == 1
    agent(session, "speaking")
    now[0] = 19.0
    agent(session, "listening")  # the notice ended
    now[0] = 20.5  # past the stall timeout, 1.5 s after the notice
    await watcher.check()
    assert session.generate_reply.call_count == 1  # no stall prompt yet
    now[0] = 19.0 + NOTICE_BEFORE_STALL_SECONDS + 0.1
    await watcher.check()
    assert session.generate_reply.call_count == 2
    stall = session.generate_reply.call_args_list[-1].kwargs["instructions"]
    assert stall == STALL_PROMPT_INSTRUCTIONS


async def test_words_at_the_pickup_do_not_block_a_later_notice(recovery):
    watcher, session, now, _, _ = recovery
    # "Hello?" at the pickup; the opening answers it and no user item comes.
    session.emit("user_input_transcribed", transcript="Hello?", is_final=True)
    session.user_state = "listening"
    watcher.start()
    watcher._task.cancel()
    now[0] = 1.0
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 1.0 + WORDLESS_ONGOING_SECONDS
    await watcher.check()
    assert len(notices(session)) == 1


async def test_sound_while_a_reply_is_prepared_is_not_counted(recovery):
    watcher, session, now, _, _ = recovery
    agent(session, "thinking")
    sound(session, now, 1.0, seconds=2.0)
    end = sound(session, now, 4.0, seconds=2.0)
    agent(session, "listening")
    now[0] = end + WORDLESS_GRACE_SECONDS
    await watcher.check()
    assert not notices(session)


async def test_a_text_sent_during_the_call_does_not_end_the_spoken_turn(recovery):
    watcher, session, now, _, _ = recovery
    session.emit("user_input_transcribed", transcript="Tuesday at three", is_final=True)
    typed = SimpleNamespace(role="user", text_content="see my message")
    session.emit("conversation_item_added", item=typed)
    now[0] = 1.0
    session.user_state = "speaking"
    session.emit("user_state_changed", new_state="speaking")
    now[0] = 1.0 + WORDLESS_ONGOING_SECONDS
    await watcher.check()
    assert not notices(session)  # the heard sentence is not thrown away
    spoken = SimpleNamespace(role="user", text_content="Tuesday at three")
    session.emit("conversation_item_added", item=spoken)
    assert watcher._text_pending is False


async def test_sound_from_a_handed_over_call_is_not_told_when_it_comes_back(
    recovery,
):
    watcher, session, now, _, permitted = recovery
    sound(session, now, 1.0, seconds=2.0)
    end = sound(session, now, 4.0, seconds=2.0)
    permitted[0] = False
    now[0] = end + WORDLESS_GRACE_SECONDS
    await watcher.check()
    permitted[0] = True
    now[0] += 1.0
    await watcher.check()
    assert not notices(session)


async def test_a_notice_that_fails_is_not_asked_for_again_every_second(recovery):
    watcher, session, now, _, _ = recovery
    session.generate_reply.side_effect = RuntimeError("session closed")
    session.user_state = "listening"
    sound(session, now, 1.0, seconds=2.0)
    end = sound(session, now, 4.0, seconds=2.0)
    now[0] = end + WORDLESS_GRACE_SECONDS
    await watcher.check()
    now[0] += 1.0
    await watcher.check()
    assert session.generate_reply.call_count == 1
