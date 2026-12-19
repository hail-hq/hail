"""Latency comes from committed SDK messages, never the deprecated session event."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import pytest
from hailhq.voicebot.agent import TurnStart, attach_event_handlers
from livekit.agents import AgentSession
from livekit.agents.llm import ChatMessage
from livekit.agents.voice.events import (
    ConversationItemAddedEvent,
    UserInputTranscribedEvent,
    UserStateChangedEvent,
)


async def test_committed_turns_store_supported_latency_metrics(monkeypatch, caplog):
    recorded = []

    async def write(_call_id, kind, payload):
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", write)
    session = AgentSession()
    tasks = attach_event_handlers(session, UUID(int=1))
    user = ChatMessage(
        role="user",
        content=["private speech"],
        metrics={"transcription_delay": 0.1, "end_of_turn_delay": 0.4},
    )
    reply = ChatMessage(
        role="assistant",
        content=["Hello."],
        metrics={
            "llm_node_ttft": 0.25,
            "tts_node_ttfb": 0.08,
            "e2e_latency": 0.75,
            "playback_latency": 0.02,
        },
    )
    for item in (user, reply):
        session.emit("conversation_item_added", ConversationItemAddedEvent(item=item))
    await asyncio.gather(*list(tasks))
    # One row per turn: the timings ride on the turn row itself.
    assert recorded == [
        (
            "user_turn",
            {
                "role": "user",
                "text": "private speech",
                "transcription_delay": 0.1,
                "end_of_utterance_delay": 0.4,
            },
        ),
        (
            "agent_turn",
            {
                "role": "assistant",
                "text": "Hello.",
                "ttft": 0.25,
                "ttfb": 0.08,
                "e2e_latency": 0.75,
                "playback_latency": 0.02,
            },
        ),
    ]
    assert "metrics_collected is deprecated" not in caplog.text
    assert "metrics_collected" not in session._events


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -1, True, "0.2"])
async def test_invalid_or_private_metrics_are_not_written(monkeypatch, invalid):
    recorded = []

    async def write(_call_id, kind, payload):
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", write)
    session = AgentSession()
    tasks = attach_event_handlers(session, UUID(int=1))
    item = SimpleNamespace(
        id="message-1",
        role="assistant",
        text_content="Hello.",
        metrics={
            "llm_node_ttft": invalid,
            "tts_node_ttfb": 0,
            "transcript": "private speech",
            "api_key": "private key",
        },
    )
    session.emit("conversation_item_added", SimpleNamespace(item=item))
    await asyncio.gather(*list(tasks))
    assert recorded == [
        ("agent_turn", {"role": "assistant", "text": "Hello.", "ttfb": 0})
    ]


async def test_final_user_turn_keeps_timings_without_an_assistant_reply(monkeypatch):
    recorded = []

    async def write(_call_id, kind, payload):
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", write)
    session = AgentSession()
    tasks = attach_event_handlers(session, UUID(int=1))
    item = ChatMessage(
        role="user", content=["Bye."], metrics={"end_of_turn_delay": 2.5}
    )
    session.emit("conversation_item_added", ConversationItemAddedEvent(item=item))
    await asyncio.gather(*list(tasks))
    assert recorded == [
        ("user_turn", {"role": "user", "text": "Bye.", "end_of_utterance_delay": 2.5})
    ]


async def test_unspoken_reply_keeps_timings_without_a_turn(monkeypatch):
    recorded = []

    async def write(_call_id, kind, payload):
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", write)
    session = AgentSession()
    tasks = attach_event_handlers(session, UUID(int=1))
    item = ChatMessage(
        role="assistant", content=["..."], metrics={"llm_node_ttft": 0.3}
    )
    session.emit("conversation_item_added", ConversationItemAddedEvent(item=item))
    await asyncio.gather(*list(tasks))
    assert recorded == [
        ("voice_metrics", {"message_id": item.id, "role": "assistant", "ttft": 0.3})
    ]


async def _user_turn_start(monkeypatch, speech, texts, started):
    """The started_speaking_at a user turn row gets, after speech stretches
    (start, end) and text arrival times, for LiveKit's turn start ``started``."""
    recorded = []

    async def write(_call_id, kind, payload):
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", write)
    session = AgentSession()
    tasks = attach_event_handlers(session, UUID(int=1))
    events = []
    for start, end in speech:
        events.append((start, "speaking"))
        events.append((end, "listening"))
    for at in texts:
        events.append((at, "text"))
    for at, what in sorted(events):
        if what == "text":
            session.emit(
                "user_input_transcribed",
                UserInputTranscribedEvent(
                    transcript="Which plan fits?", is_final=False, created_at=at
                ),
            )
        else:
            old = "listening" if what == "speaking" else "speaking"
            session.emit(
                "user_state_changed",
                UserStateChangedEvent(old_state=old, new_state=what, created_at=at),
            )
    item = ChatMessage(
        role="user",
        content=["Which plan fits?"],
        metrics={"started_speaking_at": started, "stopped_speaking_at": 1060.0},
    )
    session.emit("conversation_item_added", ConversationItemAddedEvent(item=item))
    await asyncio.gather(*list(tasks))
    [(kind, payload)] = recorded
    assert kind == "user_turn"
    return payload["started_speaking_at"]


async def test_a_noise_without_words_does_not_start_the_turn(monkeypatch):
    # A click at 1000 s brings no words; the words start at 1010 s. The
    # 0.2 s lag between the reported start and the stretch event stays.
    started = await _user_turn_start(
        monkeypatch,
        speech=[(1000.0, 1000.8), (1010.2, 1015.0)],
        texts=[1011.0, 1015.5],
        started=1000.0,
    )
    assert started == 1010.2


async def test_words_after_a_long_pause_keep_the_turn_start(monkeypatch):
    started = await _user_turn_start(
        monkeypatch,
        speech=[(1000.0, 1001.0), (1010.2, 1015.0)],
        texts=[1001.5, 1011.0],
        started=1000.0,
    )
    assert started == 1000.0


async def test_a_short_pause_keeps_the_turn_start(monkeypatch):
    # Text for the first stretch may still be on its way when the next one
    # starts this soon, so the start stays where LiveKit put it.
    started = await _user_turn_start(
        monkeypatch,
        speech=[(1000.0, 1000.8), (1002.0, 1005.0)],
        texts=[1002.5],
        started=1000.0,
    )
    assert started == 1000.0


async def test_noises_before_the_words_are_all_skipped(monkeypatch):
    started = await _user_turn_start(
        monkeypatch,
        speech=[(1000.0, 1000.5), (1005.2, 1005.4), (1012.2, 1016.0)],
        texts=[1013.0],
        started=1000.0,
    )
    assert started == 1012.2


async def test_speech_of_an_earlier_turn_does_not_move_the_start(monkeypatch):
    # The stretch at 990 s belongs to the turn before; it must not count.
    started = await _user_turn_start(
        monkeypatch,
        speech=[(990.2, 991.0), (1000.0, 1004.0)],
        texts=[1001.0],
        started=1000.0,
    )
    assert started == 1000.0


async def test_many_interim_texts_keep_the_words_of_the_first_stretch(monkeypatch):
    # A long answer sends many interim texts; the first stretch's words
    # must still count, so the start stays.
    started = await _user_turn_start(
        monkeypatch,
        speech=[(1000.0, 1001.0), (1005.2, 1060.0)],
        texts=[1001.5, *(1006.0 + i * 0.25 for i in range(200))],
        started=1000.0,
    )
    assert started == 1000.0


def test_without_interim_words_the_start_is_kept():
    # A final-only speech-to-text may send a stretch's text after the next
    # stretch starts, so a stretch without text yet is no proof of a noise.
    turn = TurnStart(interim_words=False)
    for old, new, at in (
        ("listening", "speaking", 1000.2),
        ("speaking", "listening", 1002.0),
        ("listening", "speaking", 1005.5),
    ):
        turn.on_state(old, new, at)
    turn.on_text("Which plan fits?", 1006.0)
    assert turn.started(1000.0) == 1000.0


def test_a_full_stretch_list_keeps_the_start():
    # More stretches in one turn than the list holds: the first ones are
    # gone, so the first stretch kept says nothing about the turn start.
    turn = TurnStart()
    at = 1000.2
    for _ in range(40):
        turn.on_state("listening", "speaking", at)
        turn.on_state("speaking", "listening", at + 0.3)
        at += 5.0
    turn.on_state("listening", "speaking", at)
    turn.on_text("Which plan fits?", at + 0.5)
    assert turn.started(1000.0) == 1000.0


async def test_a_long_stretch_without_text_yet_keeps_the_turn_start(monkeypatch):
    # Two seconds of speech is no noise, even when its text comes late.
    started = await _user_turn_start(
        monkeypatch,
        speech=[(1000.0, 1002.2), (1006.2, 1009.0)],
        texts=[1007.0],
        started=1000.0,
    )
    assert started == 1000.0


async def test_a_turn_start_before_its_speech_moves_to_the_speech(monkeypatch):
    # LiveKit can open a turn at the late end of the speech before it, so
    # its start comes before any speech of the turn.
    started = await _user_turn_start(
        monkeypatch,
        speech=[(1004.0, 1007.0)],
        texts=[1005.0],
        started=1000.0,
    )
    assert started == 1004.0


def test_speech_after_the_turn_ended_does_not_start_it():
    # The turn ended at 1003 s; the stretch at 1005 s is the next turn.
    turn = TurnStart()
    turn.on_state("listening", "speaking", 1005.0)
    assert turn.started(1000.0, stopped=1003.0) == 1000.0
