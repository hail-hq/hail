import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import WSMessage, WSMsgType
from hailhq.voicebot.pipeline import ResolvedLayer, build_tts
from livekit.agents import APIConnectionError, APIConnectOptions
from livekit.agents import tts as agents_tts
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS
from livekit.plugins import xai


def _fake_socket(pcm):
    """An xAI socket that answers with ``pcm`` once the text is done."""
    input_done = asyncio.Event()

    async def send(message):
        if json.loads(message)["type"] == "text.done":
            input_done.set()

    async def receive():
        await input_done.wait()
        message = next(provider_messages)
        return WSMessage(WSMsgType.TEXT, json.dumps(message), "")

    provider_messages = iter(
        [
            {"type": "audio.delta", "delta": base64.b64encode(pcm).decode()},
            {"type": "audio.done"},
        ]
    )
    return Mock(
        send_str=AsyncMock(side_effect=send),
        receive=AsyncMock(side_effect=receive),
        close=AsyncMock(),
    )


class _Down(agents_tts.TTS):
    """A first voice that fails every request, as Cartesia does in an outage."""

    def __init__(self):
        super().__init__(
            capabilities=agents_tts.TTSCapabilities(streaming=False),
            sample_rate=24000,
            num_channels=1,
        )
        self._label = "cartesia"
        self.heard = []

    def synthesize(self, text, *, conn_options=DEFAULT_API_CONNECT_OPTIONS):
        self.heard.append(text)
        return _Failed(tts=self, input_text=text, conn_options=conn_options)


class _Failed(agents_tts.ChunkedStream):
    async def _run(self, output_emitter):
        raise APIConnectionError("down")


async def test_a_backup_xai_voice_streams_the_reply_without_spell_tags(monkeypatch):
    """The first voice fails mid-call: the xAI backup in the same chain gets
    the streamed reply without <spell> markers, each code one character at a
    time, the commas kept."""
    pcm = b"\x01\x00" * 480
    socket = _fake_socket(pcm)
    session = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
    backup = build_tts(ResolvedLayer("xai", "fixture-key", {}, False), language="en")
    monkeypatch.setattr(backup._wrapped, "_ensure_session", lambda: session)
    down = _Down()
    chain = agents_tts.FallbackAdapter([down, backup], max_retry_per_tts=0)
    try:
        options = APIConnectOptions(max_retry=0, timeout=5)
        async with chain.stream(conn_options=options) as stream:
            async with asyncio.timeout(5):
                stream.push_text("Your code is <spell>201</spell>, <sp")
                stream.push_text("ell>555</spell>.")
                stream.end_input()
                frames = [chunk async for chunk in stream]
    finally:
        await chain.aclose()
        await backup.aclose()
    assert frames
    assert any("<spell>" in text for text in down.heard)
    messages = [json.loads(call.args[0]) for call in socket.send_str.await_args_list]
    sent = "".join(message.get("delta", "") for message in messages)
    # The plugin sends each word with one space after it.
    assert sent.rstrip() == "Your code is 2 0 1, 5 5 5."


async def test_xai_sends_intact_text_and_plays_provider_audio(monkeypatch):
    input_done = asyncio.Event()
    pcm = b"\x01\x00" * 480

    async def send(message):
        if json.loads(message)["type"] == "text.done":
            input_done.set()

    async def receive():
        await input_done.wait()
        message = next(provider_messages)
        return WSMessage(WSMsgType.TEXT, json.dumps(message), "")

    provider_messages = iter(
        [
            {"type": "audio.delta", "delta": base64.b64encode(pcm).decode()},
            {"type": "audio.done"},
        ]
    )
    socket = Mock(
        send_str=AsyncMock(side_effect=send),
        receive=AsyncMock(side_effect=receive),
        close=AsyncMock(),
    )
    session = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
    renderer = build_tts(ResolvedLayer("xai", "fixture-key", {}, False), language="en")
    # xAI does not read <spell> tags: it gets text without them.
    assert type(renderer._wrapped) is xai.TTS
    monkeypatch.setattr(renderer._wrapped, "_ensure_session", lambda: session)
    try:
        options = APIConnectOptions(max_retry=0)
        async with renderer.stream(conn_options=options) as stream:
            async with asyncio.timeout(2):
                stream.push_text("Yo")
                stream.push_text("ur order is ready.")
                stream.end_input()
                assert (
                    sum(
                        [
                            sample != 0
                            async for chunk in stream
                            for sample in chunk.frame.data
                        ]
                    )
                    == 480
                )
    finally:
        await renderer.aclose()
    messages = [json.loads(call.args[0]) for call in socket.send_str.await_args_list]
    # The plugin sends each word with one space after it.
    assert (
        "".join(message.get("delta", "") for message in messages).rstrip()
        == "Your order is ready."
    )
