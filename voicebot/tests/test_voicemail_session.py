"""reached_voicemail on LiveKit's real session (text mode): the AI notice
said from inside the running tool plays, then the message turn the tool
asks for (no tools in it), then the hang-up. A change in how LiveKit queues
speech from a running tool fails here, not on a call."""

import asyncio
import uuid

import pytest
from hailhq.core.agent_tools import end_call, reached_voicemail
from hailhq.core.agent_tools.spec import ToolContext
from hailhq.voicebot import voicemail as voicemail_mod
from hailhq.voicebot.agent import SpeechSanitizingAgent
from hailhq.voicebot.tools import wrap_tool
from hailhq.voicebot.voicemail import Voicemail
from livekit.agents import AgentSession

from ._fakes import ScriptedLLM

NOTICE = "Hi, this is an AI assistant calling for Northgate Dental."
MESSAGE = "This is Sam from Northgate Dental. Please call us back. Goodbye!"


async def _no_audio():
    return
    yield  # an empty async generator


async def _run_call(
    monkeypatch, first_step
) -> tuple[list[str], list[str], ScriptedLLM]:
    """A box answers mid-call; the model's first reply is ``first_step``.
    Returns what was said and when the line dropped, the keys pressed, and
    the LLM."""

    async def tone_ended(*_args, **_kwargs) -> bool:
        return True

    monkeypatch.setattr(voicemail_mod, "wait_for_tone", tone_ended)
    log: list[str] = []
    keys: list[str] = []
    live: list[AgentSession] = []

    async def say(text: str) -> None:
        await live[0].say(text, allow_interruptions=False)

    async def speak_message(instructions: str) -> None:
        await live[0].generate_reply(
            instructions=instructions, tool_choice="none", allow_interruptions=False
        )

    async def send_dtmf(digit: str) -> None:
        keys.append(digit)

    async def nothing() -> None:
        return None

    async def hangup() -> None:
        log.append("HANG UP")

    handle = Voicemail(
        call_id=uuid.uuid4(),
        leave=True,
        speaking=lambda: False,
        audio=_no_audio,
        send_dtmf=send_dtmf,
        leave_menu=nothing,
        say=say,
        notice=lambda: NOTICE,
        speak_message=speak_message,
        hang_up=nothing,
        mark_left=lambda: None,
        end_call=hangup,
    )
    tctx = ToolContext(
        call_id=handle.call_id,
        organization_id=uuid.uuid4(),
        api=None,
        hangup=hangup,
        send_dtmf=None,
        voicemail=handle,
    )
    llm = ScriptedLLM([first_step, ("text", MESSAGE)])
    # The call's own agent with the handle attached: its llm_node and
    # tts_node gates are in the path.
    agent = SpeechSanitizingAgent(
        instructions="test",
        tools=[
            wrap_tool(reached_voicemail.SPEC, tctx),
            wrap_tool(end_call.SPEC, tctx),
        ],
    )
    agent.voicemail = handle
    async with AgentSession(llm=llm) as session:
        live.append(session)
        await session.start(agent=agent)

        @session.on("conversation_item_added")
        def _added(ev):
            if getattr(ev.item, "role", None) == "assistant":
                log.append(ev.item.text_content)

        async with asyncio.timeout(10):
            await session.run(
                user_input="To leave a message, press 6 and wait for the tone."
            )
            while "HANG UP" not in log:
                await asyncio.sleep(0.05)
            # Time for a stray hang-up to show.
            await asyncio.sleep(0.2)
    return log, keys, llm


async def test_the_notice_and_the_message_play_after_the_tone(monkeypatch):
    log, keys, llm = await _run_call(
        monkeypatch, ("tool", "reached_voicemail", '{"key": "6"}')
    )
    assert keys == ["6"]
    # The notice, awaited inside the running tool, plays first, then the
    # message turn, then the hang-up. The tool asks for no reply of its own.
    assert log == [NOTICE, MESSAGE, "HANG UP"]
    assert llm.calls[-1]["tool_choice"] == "none"
    assert "recording now" in str(llm.calls[-1]["items"])


@pytest.mark.parametrize("end_call_first", [False, True])
async def test_an_end_call_beside_the_report_never_cuts_the_message(
    monkeypatch, end_call_first
):
    """The model reports the box and calls end_call in the same reply: the
    end_call is ignored, in either order, and the message is still left."""
    calls = [("reached_voicemail", '{"key": "6"}'), ("end_call", "{}")]
    if end_call_first:
        calls.reverse()
    log, keys, llm = await _run_call(monkeypatch, ("tools", calls))
    assert keys == ["6"]
    assert log == [NOTICE, MESSAGE, "HANG UP"]
    assert "recording now" in str(llm.calls[-1]["items"])


def _handle_for(hangup) -> Voicemail:
    async def nothing(*_args) -> None:
        return None

    return Voicemail(
        call_id=uuid.uuid4(),
        leave=True,
        speaking=lambda: False,
        audio=_no_audio,
        send_dtmf=nothing,
        leave_menu=nothing,
        say=nothing,
        notice=lambda: NOTICE,
        speak_message=nothing,
        hang_up=nothing,
        mark_left=lambda: None,
        end_call=hangup,
    )


async def test_a_report_that_streams_during_the_goodbye_wait_stops_end_call():
    """end_call first, reached_voicemail later in the same reply: the report
    is marked as it streams, before its tool runs, so end_call never hangs
    up, whatever order the two tools' tasks run in."""
    from types import SimpleNamespace

    log: list[str] = []

    async def hangup() -> None:
        log.append("HANG UP")

    handle = _handle_for(hangup)
    tctx = ToolContext(
        call_id=handle.call_id,
        organization_id=uuid.uuid4(),
        api=None,
        hangup=hangup,
        send_dtmf=None,
        voicemail=handle,
    )

    async def rest_of_reply_streams() -> None:
        # The reply streams in full while end_call waits for its speech.
        handle.reported = True

    context = SimpleNamespace(
        session=None,
        speech_handle=None,
        function_call=None,
        wait_for_playout=rest_of_reply_streams,
    )
    out = await wrap_tool(end_call.SPEC, tctx)({}, context)
    assert out is None
    assert log == []
    assert not handle.decided


async def test_the_agent_marks_a_streamed_report_and_clears_it_next_step():
    from livekit.agents.llm import ChatChunk, ChoiceDelta, FunctionToolCall

    async def nothing() -> None:
        return None

    handle = _handle_for(nothing)
    agent = SpeechSanitizingAgent(instructions="test")
    agent.voicemail = handle

    async def reply():
        yield ChatChunk(id="1", delta=ChoiceDelta(role="assistant", content=""))
        yield ChatChunk(
            id="1",
            delta=ChoiceDelta(
                role="assistant",
                tool_calls=[
                    FunctionToolCall(name="end_call", arguments="{}", call_id="a"),
                    FunctionToolCall(
                        name="reached_voicemail", arguments="{}", call_id="b"
                    ),
                ],
            ),
        )

    chunks = [chunk async for chunk in agent._watch_report(reply())]
    assert len(chunks) == 2
    assert handle.reported
    # The next model step starts clean: a refused report does not block
    # end_call for the rest of the call.
    agent._opening_pending = True
    assert await agent.llm_node(None, [], None) is None
    assert not handle.reported
