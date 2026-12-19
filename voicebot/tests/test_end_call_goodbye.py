"""end_call never ends a call in silence: the voicebot says the goodbye the
model left out. Runs LiveKit's real session, so a change in how it keeps a
reply's lines fails here."""

import asyncio
import uuid
from types import SimpleNamespace

import hailhq.voicebot.recovery as recovery_mod
import pytest
from hailhq.core.agent_tools import end_call
from hailhq.core.agent_tools.spec import ToolContext, ToolSpec
from hailhq.voicebot.tools import (
    END_CALL_GOODBYE,
    STILL_TALKING,
    pop_tool_outcome,
    wrap_tool,
)
from livekit.agents import Agent, AgentSession

from ._fakes import ScriptedLLM

END = ("tool", "end_call", "{}")


async def _send(_ctx, _args):
    return "sent"


async def _available(_org, _session):
    return True


SEND = ToolSpec(
    name="send_email",
    description="Send an email.",
    parameters={"type": "object", "properties": {}, "required": []},
    risk_tier="outbound_send",
    is_available=_available,
    execute=_send,
)


class Call:
    """A call on LiveKit's real session, in text mode. ``log`` holds what was
    said and when the line dropped, in order."""

    def __init__(self, steps, *, text_with_tool="", **context):
        self.llm = ScriptedLLM(steps, text_with_tool=text_with_tool)
        self.log = []

        async def hangup():
            self.log.append("HANG UP")

        self.tctx = ToolContext(
            call_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            api=None,
            hangup=hangup,
            send_dtmf=None,
            **context,
        )
        self.results = []

    async def say(self, words):
        agent = Agent(
            instructions="test",
            tools=[wrap_tool(end_call.SPEC, self.tctx), wrap_tool(SEND, self.tctx)],
        )
        async with AgentSession(llm=self.llm) as session:
            self.session = session
            await session.start(agent=agent)

            @session.on("conversation_item_added")
            def _added(ev):
                if getattr(ev.item, "role", None) == "assistant":
                    self.log.append(ev.item.text_content)

            @session.on("function_tools_executed")
            def _ran(ev):
                for call, output in ev.zipped():
                    self.results.append((call.name, output.output))
                    self.outcome = pop_tool_outcome(session, call)

            async with asyncio.timeout(10):
                await session.run(user_input=words)
        return self.log

    @property
    def goodbyes_asked(self):
        return sum(END_CALL_GOODBYE in str(call["items"]) for call in self.llm.calls)


async def test_a_silent_end_call_says_goodbye_before_the_hang_up():
    call = Call([END, ("text", "Goodbye, Sam!"), ("text", "")])
    log = await call.say("That is all, thanks.")
    assert log[:2] == ["Goodbye, Sam!", "HANG UP"]
    assert call.goodbyes_asked == 1
    assert call.llm.calls[1]["tool_choice"] == "none"


async def test_a_silent_end_call_after_another_tool_says_goodbye():
    """A line before an earlier tool ("One moment") is not a goodbye."""

    class OneMoment(ScriptedLLM):
        """Says a few words with the first tool only."""

        def chat(self, **kwargs):
            stream = super().chat(**kwargs)
            self._text_with_tool = "One moment." if len(self.calls) == 1 else ""
            return stream

    steps = [("tool", "send_email", "{}"), END, ("text", "Goodbye, Sam!"), ("text", "")]
    call = Call(steps)
    call.llm = OneMoment(steps)
    log = await call.say("Yes, send it.")
    assert log[:3] == ["One moment.", "Goodbye, Sam!", "HANG UP"]


async def test_a_spoken_goodbye_is_not_said_twice():
    call = Call([END, ("text", "")], text_with_tool="Thanks, goodbye!")
    log = await call.say("That is all, thanks.")
    assert log[:2] == ["Thanks, goodbye!", "HANG UP"]
    assert call.goodbyes_asked == 0


@pytest.mark.parametrize("unspoken", ["...", "\n", '{"reason": "done"}'])
async def test_text_the_voice_never_says_is_not_a_goodbye(unspoken):
    call = Call([END, ("text", "Goodbye, Sam!"), ("text", "")], text_with_tool=unspoken)
    log = await call.say("That is all, thanks.")
    assert log[:3] == [unspoken, "Goodbye, Sam!", "HANG UP"]


async def test_a_recording_gets_no_goodbye_and_the_call_ends():
    """On a voicemail box the model answers "...", which is never spoken
    (END_CALL_GOODBYE)."""
    call = Call([END, ("text", "..."), ("text", "")])
    log = await call.say("Leave a message after the tone.")
    assert log[:2] == ["...", "HANG UP"]
    assert call.goodbyes_asked == 1


async def test_no_goodbye_where_the_agent_must_stay_quiet():
    """A phone menu, a hold, a handover contact on the line."""
    call = Call([END, ("text", "")], can_speak=lambda: False)
    assert (await call.say("Press 1 for sales."))[0] == "HANG UP"
    assert call.goodbyes_asked == 0


async def test_talking_over_that_goodbye_keeps_the_call():
    talking = iter([False, True])
    call = Call(
        [END, ("text", "Goodbye, Sam!"), ("text", "Sure, go on.")],
        spoke_since=lambda _t: next(talking),
    )
    log = await call.say("That is all, thanks.")
    assert log == ["Goodbye, Sam!", "Sure, go on."]
    assert call.results == [("end_call", STILL_TALKING)]
    assert call.outcome["ok"] is False


async def test_a_short_word_that_stops_that_goodbye_keeps_the_call():
    """Too short for ``spoke_since``, and their turn has not ended yet."""

    class Wait(ScriptedLLM):
        """Their word stops the goodbye while the model writes it."""

        def chat(self, **kwargs):
            stream = super().chat(**kwargs)
            if len(self.calls) == 2:
                asyncio.get_running_loop().call_soon(stop)
            return stream

    call = Call([])
    call.llm = Wait([END, ("text", "Goodbye, Sam!"), ("text", "Sure, go on.")])

    def stop():
        call.session.current_speech.interrupt(source="user_turn")

    log = await call.say("That is all, thanks.")
    assert "HANG UP" not in log
    assert log[-1] == "Sure, go on."
    assert call.results == [("end_call", STILL_TALKING)]


async def test_someone_already_talking_gets_no_goodbye():
    call = Call([END, ("text", "Sure, go on.")], spoke_since=lambda _t: True)
    assert await call.say("That is all, thanks.") == ["Sure, go on."]
    assert call.goodbyes_asked == 0


class _Handle:
    def __init__(self):
        self.chat_items = []
        self.dropped = False

    async def wait_for_playout(self):
        await asyncio.Event().wait()

    def done(self):
        return False

    def interrupt(self, *, force=False):
        self.dropped = force


class _RunContext:
    function_call = None

    def __init__(self, generate_reply):
        self.session = SimpleNamespace(generate_reply=generate_reply)
        self.speech_handle = _Handle()

    async def wait_for_playout(self):
        pass


async def _run_end_call(generate_reply):
    call = Call([])
    tool = wrap_tool(end_call.SPEC, call.tctx)
    task = asyncio.create_task(tool({}, _RunContext(generate_reply)))
    return call, task


@pytest.mark.parametrize("broken", [True, False], ids=["raises", "never plays"])
async def test_a_goodbye_that_fails_still_ends_the_call(monkeypatch, broken):
    monkeypatch.setattr(recovery_mod, "GOODBYE_SECONDS", 0.05)

    def reply(**_kwargs):
        if broken:
            raise RuntimeError("session closed")
        return _Handle()

    call, task = await _run_end_call(reply)
    assert await asyncio.wait_for(task, 2) == "Call ended."
    assert call.log == ["HANG UP"]


async def test_a_turn_of_theirs_cancels_the_goodbye_and_the_hang_up():
    """LiveKit cancels a running tool when the other party takes a turn."""
    goodbye = _Handle()
    started = asyncio.Event()

    def reply(**_kwargs):
        started.set()
        return goodbye

    call, task = await _run_end_call(reply)
    await started.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert goodbye.dropped
    assert call.log == []
