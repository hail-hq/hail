"""Fake plugins for hermetic voicebot tests.

LiveKit Agents does not ship a public testing fixture module (the
``tests/fake_*.py`` files in the upstream repo are not packaged on PyPI).
This module reimplements the minimum needed to drive
``AgentSession.run(user_input=...)`` in text mode without hitting any real
provider:

* :class:`FakeLLM` — single canned assistant reply.

STT and TTS are intentionally not faked — ``AgentSession.run(user_input=...)``
runs in **text mode** per ``docs.livekit.io/agents/build/testing/`` (verified
2026-04-28), so neither component is exercised. If we ever assert audio
output, we'll need to vendor a fake TTS too.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from livekit import rtc
from livekit.agents.llm import (
    LLM,
    ChatChunk,
    ChatContext,
    ChoiceDelta,
    FunctionToolCall,
    LLMStream,
    Tool,
    ToolChoice,
)
from livekit.agents.types import (
    DEFAULT_API_CONNECT_OPTIONS,
    NOT_GIVEN,
    APIConnectOptions,
    NotGivenOr,
)


class FakeLLM(LLM):
    """An LLM that emits one canned assistant chunk regardless of input.

    Modeled on the upstream ``tests/fake_llm.py`` but stripped to the
    minimum: no ttft/duration tracking, no tool calls. Adequate for asserting
    "an assistant turn fired" and "the user turn was observed by our
    handlers".
    """

    def __init__(self, *, reply: str = "ack") -> None:
        super().__init__()
        self._reply = reply

    @property
    def reply(self) -> str:
        return self._reply

    def chat(
        self,
        *,
        chat_ctx: ChatContext,
        tools: list[Tool] | None = None,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
        parallel_tool_calls: NotGivenOr[bool] = NOT_GIVEN,
        tool_choice: NotGivenOr[ToolChoice] = NOT_GIVEN,
        extra_kwargs: NotGivenOr[dict[str, Any]] = NOT_GIVEN,
    ) -> LLMStream:
        return _FakeLLMStream(
            self,
            chat_ctx=chat_ctx,
            tools=tools or [],
            conn_options=conn_options,
        )


class _FakeLLMStream(LLMStream):
    def __init__(
        self,
        llm: FakeLLM,
        *,
        chat_ctx: ChatContext,
        tools: list[Tool],
        conn_options: APIConnectOptions,
    ) -> None:
        super().__init__(llm, chat_ctx=chat_ctx, tools=tools, conn_options=conn_options)
        self._fake = llm

    async def _run(self) -> None:
        # ``LLMStream`` exposes no public emit API; mirrors upstream's
        # tests/fake_llm.py (verified 2026-04-28) which writes to
        # ``self._event_ch`` directly.
        self._event_ch.send_nowait(
            ChatChunk(
                id=str(id(self)),
                delta=ChoiceDelta(
                    role="assistant",
                    content=self._fake.reply,
                    tool_calls=[],
                ),
            )
        )


class FakeSpeechHandle:
    """Stand-in for livekit.agents.voice.SpeechHandle.

    Verified shape against
    .venv/lib/python3.11/site-packages/livekit/agents/voice/speech_handle.py:
    the surface we depend on is just ``await handle.wait_for_playout()``.
    """

    def __init__(self) -> None:
        self.played_out = False

    async def wait_for_playout(self) -> None:
        self.played_out = True

    def __await__(self) -> Any:
        # Mirrors the real SpeechHandle being awaitable directly (the
        # entrypoint does ``await session.say(...)`` without capturing a
        # handle). Resolving immediately is enough for ordering assertions.
        async def _resolve() -> FakeSpeechHandle:
            return self

        return _resolve().__await__()


class FakeAnnouncingSession:
    """Stand-in for AgentSession that records ``.say()`` calls.

    Verified shape against
    .venv/lib/python3.11/site-packages/livekit/agents/voice/agent_session.py:
    the surface we depend on is just ``session.say(text, *, allow_interruptions)``
    returning a handle with ``wait_for_playout()``.
    """

    def __init__(self) -> None:
        self.say_calls: list[tuple[str, bool]] = []
        self.generate_reply_calls: list[str | None] = []
        self.last_handle: FakeSpeechHandle | None = None
        # Utterances already spoken or requested at each clear_user_turn().
        self.cleared_after: list[int] = []

    def clear_user_turn(self) -> None:
        self.cleared_after.append(len(self.say_calls) + len(self.generate_reply_calls))

    def say(self, text: str, *, allow_interruptions: bool) -> FakeSpeechHandle:
        self.say_calls.append((text, allow_interruptions))
        handle = FakeSpeechHandle()
        self.last_handle = handle
        return handle

    def generate_reply(self, *, instructions: str | None = None) -> FakeSpeechHandle:
        self.generate_reply_calls.append(instructions)
        return FakeSpeechHandle()


class FakeLocalTrack:
    """A published local track: records ``mute`` / ``unmute`` calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def mute(self) -> None:
        self.calls.append("mute")

    def unmute(self) -> None:
        self.calls.append("unmute")


class FakeTrackPublication:
    """``LocalTrackPublication``: ``kind`` and ``track``."""

    def __init__(self, kind: int, track: FakeLocalTrack) -> None:
        self.kind = kind
        self.track = track


class FakeLocalParticipant:
    """Records ``publish_dtmf`` calls made by the DTMF handle.

    Verified shape against livekit/rtc/participant.py:
    ``publish_dtmf(*, code: int, digit: str)``.
    """

    def __init__(self) -> None:
        self.identity = "agent-hail"
        self.dtmf: list[tuple[int, str]] = []
        self.audio_track = FakeLocalTrack()
        self.video_track = FakeLocalTrack()
        self.track_publications = {
            "TR_audio": FakeTrackPublication(
                rtc.TrackKind.KIND_AUDIO, self.audio_track
            ),
            "TR_video": FakeTrackPublication(
                rtc.TrackKind.KIND_VIDEO, self.video_track
            ),
        }

    async def publish_dtmf(self, *, code: int, digit: str) -> None:
        self.dtmf.append((code, digit))


# Every fake room of the running test by name: the caller's room and the
# call flow ring rooms (hailhq.voicebot.ring_room). Reset by conftest.
FAKE_ROOMS: dict[str, FakeRoom] = {}


def fake_room(name: str) -> FakeRoom:
    """The fake room ``name``, made on first use (LiveKit makes a room when
    someone joins it)."""
    room = FAKE_ROOMS.get(name)
    if room is None:
        room = FAKE_ROOMS[name] = FakeRoom(name)
    return room


class FakeRoom:
    """Minimal ``ctx.room``: the local participant, a name, and the remote
    participants by identity."""

    def __init__(self, name: str = "hail-test") -> None:
        self.name = name
        self.local_participant = FakeLocalParticipant()
        self.remote_participants: dict[str, object] = {}
        self.handlers: dict[str, list] = {}
        self.connected = False
        FAKE_ROOMS.setdefault(name, self)

    async def connect(self, url: str, token: str) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    def on(self, event: str, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def off(self, event: str, handler) -> None:
        self.handlers.get(event, []).remove(handler)

    def emit(self, event: str, *args) -> None:
        for handler in list(self.handlers.get(event, [])):
            handler(*args)


class FakeSip:
    """``ctx.api.sip``: ``create_sip_participant`` is an ``AsyncMock``."""

    def __init__(self) -> None:
        self.create_sip_participant = AsyncMock()


class FakeRoomService:
    """``ctx.api.room``: ``remove_participant``, ``delete_room`` and
    ``move_participant`` are ``AsyncMock``s."""

    def __init__(self) -> None:
        self.remove_participant = AsyncMock()
        self.delete_room = AsyncMock()
        self.move_participant = AsyncMock()


class FakeLKApi:
    """``ctx.api`` (a ``LiveKitAPI``): the SIP and room services."""

    def __init__(self) -> None:
        self.sip = FakeSip()
        self.room = FakeRoomService()


class FakeAudioToggle:
    """``session.input`` / ``session.output``: records ``set_audio_enabled``."""

    def __init__(self) -> None:
        self.enabled: list[bool] = []

    def set_audio_enabled(self, enabled: bool) -> None:
        self.enabled.append(enabled)


class FakeBridgeSession:
    """AgentSession surface used by the bridge handle: ``say`` plus the
    ``input`` / ``output`` audio toggles."""

    def __init__(self) -> None:
        self.said: list[str] = []
        self.input = FakeAudioToggle()
        self.output = FakeAudioToggle()

    def say(self, text: str, *, allow_interruptions: bool = True) -> FakeSpeechHandle:
        self.said.append(text)
        return FakeSpeechHandle()


class FakeParticipant:
    """A SIP ``RemoteParticipant`` as seen by the disconnect handler."""

    def __init__(self, identity: str, reason: int) -> None:
        self.identity = identity
        self.kind = rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        self.disconnect_reason = reason


class FakeJobContext:
    """Stand-in for livekit.agents.JobContext.

    Verified shape against livekit/agents/job.py: we need
    ``ctx.shutdown(reason=…)``, ``ctx.delete_room()`` (returns an
    awaitable resolving to the DeleteRoomResponse; a completed Future here),
    and ``ctx.room.local_participant`` for the DTMF handle.
    """

    def __init__(self) -> None:
        self.shutdown_calls: list[str] = []
        self.delete_room_calls: int = 0
        self.delete_room_error: Exception | None = None
        self.deleted_rooms: list[str] = []
        self.room = FakeRoom()
        FAKE_ROOMS[self.room.name] = self.room
        self.api = FakeLKApi()
        self.api.room.delete_room = AsyncMock(side_effect=self._delete_room_request)
        self.api.room.move_participant = AsyncMock(side_effect=self._move)
        # An answered dial puts the contact's leg in the room.
        self.api.sip.create_sip_participant.side_effect = self._join

    def _join(self, req: object) -> None:
        identity = req.participant_identity  # type: ignore[attr-defined]
        room = getattr(req, "room_name", "") or self.room.name
        joined = SimpleNamespace(identity=identity, kind=None, attributes={})
        target = self.room if room == self.room.name else fake_room(room)
        target.remote_participants[identity] = joined

    def shutdown(self, reason: str = "") -> None:
        self.shutdown_calls.append(reason)

    async def _delete_room_request(self, request) -> None:
        if request.room != self.room.name:
            # A ring room: deleting it hangs up everyone in it.
            ring = fake_room(request.room)
            for participant in list(ring.remote_participants.values()):
                ring.remote_participants.pop(participant.identity, None)
                ring.emit("participant_disconnected", participant)
            self.deleted_rooms.append(request.room)
            return
        await self.delete_room()

    async def _move(self, request) -> None:
        src = fake_room(request.room)
        dest = (
            self.room
            if request.destination_room == self.room.name
            else (fake_room(request.destination_room))
        )
        participant = src.remote_participants.pop(request.identity)
        src.emit("participant_disconnected", participant)
        dest.remote_participants[request.identity] = participant
        dest.emit("participant_connected", participant)

    def delete_room(self) -> asyncio.Future[None]:
        self.delete_room_calls += 1
        fut: asyncio.Future[None] = asyncio.get_event_loop().create_future()
        if self.delete_room_error is not None:
            fut.set_exception(self.delete_room_error)
        else:
            fut.set_result(None)
        return fut


__all__ = [
    "FakeAnnouncingSession",
    "FakeAudioToggle",
    "FakeBridgeSession",
    "FakeJobContext",
    "FakeLKApi",
    "FakeLLM",
    "FakeLocalParticipant",
    "FakeParticipant",
    "FakeRoom",
    "FakeSip",
    "FakeSpeechHandle",
]


class ScriptedLLM(LLM):
    """An LLM that answers each ``chat`` call with the next scripted step:
    ``("text", reply)``, ``("tool", name, arguments_json)``, or
    ``("tools", [(name, arguments_json), ...])`` for tool calls made in one
    reply. Records what each call saw (chat items, tools, tool_choice)."""

    def __init__(
        self, steps: list[tuple[str, ...]], *, text_with_tool: str = ""
    ) -> None:
        super().__init__()
        self._steps = list(steps)
        self._text_with_tool = text_with_tool
        self.calls: list[dict[str, Any]] = []
        self.aclosed = False

    def chat(
        self,
        *,
        chat_ctx: ChatContext,
        tools: list[Tool] | None = None,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
        parallel_tool_calls: NotGivenOr[bool] = NOT_GIVEN,
        tool_choice: NotGivenOr[ToolChoice] = NOT_GIVEN,
        extra_kwargs: NotGivenOr[dict[str, Any]] = NOT_GIVEN,
    ) -> LLMStream:
        self.calls.append(
            {
                "items": list(chat_ctx.items),
                "tools": list(tools or []),
                "tool_choice": tool_choice,
            }
        )
        return _ScriptedStream(
            self,
            self._steps.pop(0),
            chat_ctx=chat_ctx,
            tools=tools or [],
            conn_options=conn_options,
        )

    async def aclose(self) -> None:
        self.aclosed = True


class _ScriptedStream(LLMStream):
    def __init__(
        self,
        llm: ScriptedLLM,
        step: tuple[str, ...],
        *,
        chat_ctx: ChatContext,
        tools: list[Tool],
        conn_options: APIConnectOptions,
    ) -> None:
        super().__init__(llm, chat_ctx=chat_ctx, tools=tools, conn_options=conn_options)
        self._step = step
        self._scripted = llm

    async def _run(self) -> None:
        if self._step[0] == "text":
            delta = ChoiceDelta(role="assistant", content=self._step[1])
        else:
            calls = (
                self._step[1]
                if self._step[0] == "tools"
                else [(self._step[1], self._step[2])]
            )
            delta = ChoiceDelta(
                role="assistant",
                content=self._scripted._text_with_tool or None,
                tool_calls=[
                    FunctionToolCall(
                        name=name,
                        arguments=arguments,
                        call_id=(
                            f"call_{len(self._scripted.calls)}_{index}"
                            if index
                            else f"call_{len(self._scripted.calls)}"
                        ),
                    )
                    for index, (name, arguments) in enumerate(calls)
                ],
            )
        self._event_ch.send_nowait(ChatChunk(id=str(id(self)), delta=delta))


async def until(condition) -> None:
    """Wait for ``condition`` to hold. A fixed sleep is too short on a slow
    machine and too long on a fast one."""
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.005)
