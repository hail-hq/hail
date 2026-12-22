"""reached_voicemail on LiveKit's real session (text mode): the AI notice
said from inside the running tool plays, then the message turn the tool
asks for (no tools in it), then the hang-up. A change in how LiveKit queues
speech from a running tool fails here, not on a call."""

import asyncio
import uuid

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


async def test_the_notice_and_the_message_play_after_the_tone(monkeypatch):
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
    llm = ScriptedLLM(
        [
            ("tool", "reached_voicemail", '{"leave_message": true, "key": "6"}'),
            ("text", MESSAGE),
        ]
    )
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
    assert keys == ["6"]
    # The notice, awaited inside the running tool, plays first, then the
    # message turn, then the hang-up. The tool asks for no reply of its own.
    assert log == [NOTICE, MESSAGE, "HANG UP"]
    assert llm.calls[-1]["tool_choice"] == "none"
    assert "recording now" in str(llm.calls[-1]["items"])
