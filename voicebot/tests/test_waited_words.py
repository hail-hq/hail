"""Words said before the caller heard a reply: a model check decides whether
that reply already answers them. No word lists."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import short_speech
from hailhq.voicebot.agent import SpeechSanitizingAgent, speech_text
from hailhq.voicebot.amd import customer_model
from hailhq.voicebot.short_speech import (
    WaitedWords,
    answered_by_reply,
    asked_before_reply,
    last_reply_text,
    said_before_asked,
)
from livekit.agents import (
    AgentSession,
    APIConnectionError,
    StopResponse,
    function_tool,
)
from livekit.agents.llm import (
    LLM,
    ChatChunk,
    ChatContext,
    ChatMessage,
    ChoiceDelta,
    FunctionCall,
    FunctionCallOutput,
    LLMStream,
)
from livekit.agents.stt import SpeechEventType
from livekit.agents.types import APIConnectOptions
from livekit.agents.voice.agent_session import SessionConnectOptions
from livekit.agents.voice.io import AudioOutput, AudioOutputCapabilities

from ._fakes import ScriptedLLM
from .test_opening_audio import _Voice

REPLY = "Yes, Friday works. What time would you like?"


def waited_turn(monkeypatch, check):
    """An agent whose last reply played while the caller's words waited."""
    agent = SpeechSanitizingAgent(instructions="test")
    agent.keep_turn = Mock()
    agent._drop_early_reply = Mock()
    agent._chat_ctx.add_message(role="user", content="Can I come in on Friday?")
    agent._chat_ctx.add_message(role="assistant", content=REPLY)
    agent.waited_words_llm = lambda: object()
    agent.speech_length.set_words_waiting(1)
    agent.speech_length.on_agent_state("thinking", "speaking", 1.0)
    agent.speech_length.words_passed()
    agent.speech_length.set_words_waiting(0)
    monkeypatch.setattr(agent_mod, "answered_by_reply", check)
    return agent


async def test_words_the_reply_already_answered_get_no_reply_of_their_own(
    monkeypatch,
):
    check = AsyncMock(return_value=True)
    agent = waited_turn(monkeypatch, check)
    words = ChatMessage(role="user", content=["Hello? Hello?"])
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(ChatContext(), words)
    check.assert_awaited_once()
    _llm, reply, said = check.await_args.args
    assert (reply, said) == (REPLY, "Hello? Hello?")
    # Kept in the history, so later replies know them; no early reply plays.
    agent.keep_turn.assert_called_once_with(words)
    agent._drop_early_reply.assert_called_once()


async def test_words_the_reply_did_not_answer_get_a_reply(monkeypatch):
    agent = waited_turn(monkeypatch, AsyncMock(return_value=False))
    words = ChatMessage(role="user", content=["No, Thursday."])
    await agent.on_user_turn_completed(ChatContext(), words)
    agent.keep_turn.assert_not_called()


async def test_words_during_a_phone_menu_always_get_a_reply(monkeypatch):
    """A menu's "Are you still there? Please choose" only checks the caller
    is there, yet it needs a key press: the agent always replies to it."""
    check = AsyncMock(return_value=True)
    agent = waited_turn(monkeypatch, check)
    agent.phone_menu = SimpleNamespace(
        active=True, observe=AsyncMock(return_value=None)
    )
    agent.release_opening = Mock()
    words = ChatMessage(role="user", content=["Are you still there?"])
    await agent.on_user_turn_completed(ChatContext(), words)
    check.assert_not_awaited()
    agent.keep_turn.assert_not_called()


async def test_the_check_is_made_once_and_only_after_a_reply_played(monkeypatch):
    check = AsyncMock(return_value=True)
    agent = waited_turn(monkeypatch, check)
    words = ChatMessage(role="user", content=["Hello?"])
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(ChatContext(), words)
    # The next turn is an ordinary one: answered, no check.
    await agent.on_user_turn_completed(ChatContext(), words)
    check.assert_awaited_once()


class _FailingLLM:
    def chat(self, **_kwargs):
        raise RuntimeError("provider down")


async def test_a_check_that_fails_or_has_no_model_lets_the_reply_happen():
    assert await answered_by_reply(None, REPLY, "Hello?") is False
    assert await answered_by_reply(_FailingLLM(), REPLY, "Hello?") is False
    assert await answered_by_reply(object(), "", "Hello?") is False


async def test_the_check_reads_the_label_the_model_saved(monkeypatch):
    seen = []

    async def classify(llm, prompt, *messages, labels):
        seen.append((prompt, messages, labels))
        return WaitedWords.ANSWERED

    monkeypatch.setattr(short_speech, "classify_speech", classify)
    assert await answered_by_reply(object(), REPLY, "Are you there?") is True
    _prompt, messages, labels = seen[0]
    assert labels is WaitedWords
    assert REPLY in messages[0] and "Are you there?" in messages[1]
    monkeypatch.setattr(
        short_speech, "classify_speech", AsyncMock(return_value=WaitedWords.NEW)
    )
    assert await answered_by_reply(object(), REPLY, "At ten.") is False


def test_the_reply_checked_is_the_agents_latest():
    ctx = ChatContext()
    assert last_reply_text(ctx) == ""
    ctx.add_message(role="assistant", content="First.")
    ctx.add_message(role="user", content="Okay.")
    ctx.add_message(role="assistant", content="Second.")
    assert last_reply_text(ctx) == "Second."
    # Ends with the caller's words: the reply that played was cut before it
    # was saved. An older reply never stands in for it.
    ctx.add_message(role="user", content="Hello?")
    assert last_reply_text(ctx) == ""
    # A line said before a tool ran is part of the reply the caller heard.
    ctx.add_message(role="user", content="Can I come in on Friday?")
    ctx.add_message(role="assistant", content="Let me check.")
    ctx.items.append(FunctionCall(call_id="c0", name="check_day", arguments="{}"))
    ctx.items.append(
        FunctionCallOutput(
            call_id="c0", name="check_day", output="open", is_error=False
        )
    )
    ctx.add_message(role="assistant", content="Yes, Friday works.")
    assert last_reply_text(ctx) == "Let me check. Yes, Friday works."
    # A tool ran after the last line said and its answer is not said yet:
    # that line is not the whole reply, so nothing stands in for it.
    ctx.add_message(role="user", content="And Saturday?")
    ctx.add_message(role="assistant", content="Let me check.")
    ctx.items.append(FunctionCall(call_id="c1", name="check_day", arguments="{}"))
    ctx.items.append(
        FunctionCallOutput(
            call_id="c1", name="check_day", output="open", is_error=False
        )
    )
    assert last_reply_text(ctx) == ""


def test_the_check_runs_only_on_calls_on_hails_models():
    """A call on the customer's own model sends its text to no other model:
    there the check is skipped, and words that waited always get a reply."""
    own_org = {"llm": SimpleNamespace(fallback_enabled=False)}
    org_with_fallback = {"llm": SimpleNamespace(fallback_enabled=True)}
    assert not customer_model({}, llm_override=False)
    assert not customer_model(None, llm_override=False)
    assert not customer_model(org_with_fallback, llm_override=False)
    assert customer_model({}, llm_override=True)
    assert customer_model(own_org, llm_override=False)


async def test_no_check_model_means_the_words_get_a_reply(monkeypatch):
    agent = waited_turn(monkeypatch, answered_by_reply)
    agent.waited_words_llm = None
    words = ChatMessage(role="user", content=["Hello?"])
    await agent.on_user_turn_completed(ChatContext(), words)
    agent.keep_turn.assert_not_called()


async def test_a_slow_check_lets_the_reply_happen(monkeypatch):
    """The check runs before the reply: past its time limit, the words get
    their reply."""
    monkeypatch.setattr(short_speech, "WAITED_WORDS_CHECK_SECONDS", 0.05)

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(1)
        return WaitedWords.ANSWERED

    monkeypatch.setattr(short_speech, "classify_speech", slow)
    assert await answered_by_reply(object(), REPLY, "Hello?") is False


def test_the_check_knows_what_the_reply_was_written_for():
    """A short "Yes." answers only what was asked: the check gets those
    words too, so it never takes the reply for an answer to another
    question said while it was written."""
    ctx = ChatContext()
    assert asked_before_reply(ctx) == ""
    ctx.add_message(role="assistant", content="Hi, how can I help?")
    ctx.add_message(role="user", content="Can I come in on Friday?")
    ctx.add_message(role="user", content="Um, sorry.")
    ctx.add_message(role="assistant", content="Yes.")
    # The words checked are the new turn, not yet in the history.
    assert asked_before_reply(ctx) == "Can I come in on Friday? Um, sorry."


def test_the_asked_words_are_found_past_a_line_said_before_a_tool():
    """A reply that ran a tool is two messages ("Let me check.", then the
    answer): the words asked come before both."""
    ctx = ChatContext()
    ctx.add_message(role="user", content="Can I come in on Friday?")
    ctx.add_message(role="assistant", content="Let me check.")
    ctx.items.append(FunctionCall(call_id="c0", name="check_day", arguments="{}"))
    ctx.items.append(
        FunctionCallOutput(
            call_id="c0", name="check_day", output="open", is_error=False
        )
    )
    ctx.add_message(role="assistant", content="Yes.")
    assert asked_before_reply(ctx) == "Can I come in on Friday?"


def test_a_question_already_heard_is_not_part_of_a_later_check_in():
    """The agent asks, hears nothing and checks in. "Yes." said while the
    check-in was written answers the question they had heard: the check gets
    it as "Before", never as part of the reply they had not heard yet."""
    ctx = ChatContext()
    ctx.add_message(role="user", content="Is ten free?")
    ctx.add_message(role="assistant", content="It is. Shall I book it?")
    ctx.add_message(role="assistant", content="Are you still there?")
    assert last_reply_text(ctx) == "Are you still there?"
    assert asked_before_reply(ctx) == ""
    assert said_before_asked(ctx).endswith("Agent: It is. Shall I book it?")
    # A tool that asked for no reply does not join the two lines.
    ctx.items[2:2] = [
        FunctionCall(call_id="c1", name="save_note", arguments="{}"),
        FunctionCallOutput(
            call_id="c1",
            name="save_note",
            output="",
            is_error=False,
            reply_required=False,
        ),
    ]
    assert last_reply_text(ctx) == "Are you still there?"
    assert said_before_asked(ctx).endswith("Agent: It is. Shall I book it?")


def test_lines_said_while_a_tool_ran_are_part_of_its_reply():
    """Also when the tool call is dated before the line said beside it."""
    ctx = ChatContext()
    ctx.add_message(role="user", content="Can I come in on Friday?")
    ctx.items.append(FunctionCall(call_id="c1", name="check_day", arguments="{}"))
    ctx.add_message(role="assistant", content="Let me check.")
    ctx.add_message(role="assistant", content="Still looking.")
    ctx.items.append(
        FunctionCallOutput(
            call_id="c1", name="check_day", output="open", is_error=False
        )
    )
    ctx.add_message(role="assistant", content="Yes.")
    assert last_reply_text(ctx) == "Let me check. Still looking. Yes."
    assert asked_before_reply(ctx) == "Can I come in on Friday?"


def test_a_question_asked_before_a_tool_ran_is_one_they_already_heard():
    """The agent asks something, then runs a tool. "Yes." said while the tool
    runs answers that question: the check gets it as "Before" too."""
    ctx = ChatContext()
    ctx.add_message(role="assistant", content="Hi, how can I help?")
    ctx.add_message(role="user", content="Is Friday free?")
    ctx.add_message(role="assistant", content="Let me look. For two?")
    ctx.items.append(FunctionCall(call_id="c1", name="check_day", arguments="{}"))
    ctx.items.append(
        FunctionCallOutput(
            call_id="c1", name="check_day", output="open", is_error=False
        )
    )
    ctx.add_message(role="assistant", content="Friday is free.")
    assert last_reply_text(ctx) == "Let me look. For two? Friday is free."
    assert said_before_asked(ctx) == (
        "Agent: Hi, how can I help?\nAgent: Let me look. For two?"
    )


def test_a_question_left_open_some_turns_ago_reaches_the_check():
    """ "Okay." can accept an offer made more than one agent turn earlier. The
    caller's lines come too, so a settled question reads as settled."""
    ctx = ChatContext()
    ctx.add_message(role="assistant", content="Shall I book ten?")
    ctx.add_message(role="user", content="Um.")
    ctx.add_message(role="assistant", content="Take your time.")
    ctx.add_message(role="user", content="Let me see.")
    ctx.add_message(role="assistant", content="Sure.")
    assert asked_before_reply(ctx) == "Let me see."
    assert said_before_asked(ctx) == (
        "Agent: Shall I book ten?\nCaller: Um.\nAgent: Take your time."
    )


def test_an_answer_cut_before_a_check_in_is_never_checked_against():
    """The caller still waits for the rest of the answer."""
    ctx = ChatContext()
    ctx.add_message(role="user", content="When do you open?")
    ctx.add_message(role="assistant", content="We op", interrupted=True)
    ctx.add_message(role="assistant", content="Are you still there?")
    assert last_reply_text(ctx) == ""


def test_a_reply_cut_part_way_is_never_checked_against():
    """The caller did not hear the rest of it, so "Hello?" after it still
    needs a reply."""
    ctx = ChatContext()
    ctx.add_message(role="user", content="When do you open?")
    ctx.add_message(role="assistant", content="We op", interrupted=True)
    assert last_reply_text(ctx) == ""


async def test_text_that_is_never_spoken_is_not_part_of_the_reply(monkeypatch):
    """The history keeps text the voice drops: "..." after a tool, and tool
    syntax. The caller did not hear it, so it answers nothing."""
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(agent_mod, "answered_by_reply", check)
    agent = SpeechSanitizingAgent(instructions="test")
    ctx = agent._chat_ctx
    ctx.add_message(role="user", content="When do you open?")
    ctx.add_message(role="assistant", content="Let me check.")
    ctx.items.append(FunctionCall(call_id="c1", name="hours", arguments="{}"))
    ctx.items.append(
        FunctionCallOutput(call_id="c1", name="hours", output="8", is_error=False)
    )
    ctx.add_message(role="assistant", content="...")
    words = ChatMessage(role="user", content=["Hello?"])
    await agent._answered_by_reply(words, None)
    # The tool's answer was never said: nothing to check the words against.
    assert check.await_args.args[1] == ""

    ctx.add_message(role="user", content="And on Sunday?")
    ctx.add_message(role="assistant", content='One moment.\n{"answer": "Closed"}')
    assert last_reply_text(ctx, speech_text) == "One moment."


async def test_the_check_knows_the_question_the_agent_asked_before(monkeypatch):
    """A short "Okay." can answer a question the agent asked before the
    reply: the check gets that question too."""
    seen = []

    async def classify(llm, prompt, *messages, labels):
        seen.append(messages)
        return WaitedWords.NEW

    monkeypatch.setattr(short_speech, "classify_speech", classify)
    agent = SpeechSanitizingAgent(instructions="test")
    agent.waited_words_llm = lambda: object()
    ctx = agent._chat_ctx
    ctx.add_message(role="assistant", content="Shall I book ten?")
    ctx.add_message(role="user", content="Um.")
    ctx.add_message(role="assistant", content="Take your time.")
    assert said_before_asked(ctx) == "Agent: Shall I book ten?"
    words = ChatMessage(role="user", content=["Okay."])
    assert await agent._answered_by_reply(words, None) is False
    assert seen == [
        (
            "Before:\nAgent: Shall I book ten?",
            "Asked:\nUm.",
            "Reply:\nTake your time.",
            "Words:\nOkay.",
        )
    ]


async def test_the_asked_words_reach_the_check(monkeypatch):
    seen = []

    async def classify(llm, prompt, *messages, labels):
        seen.append(messages)
        return WaitedWords.NEW

    monkeypatch.setattr(short_speech, "classify_speech", classify)
    await answered_by_reply(object(), "Yes.", "Do you take cards?", asked="Friday?")
    assert [m.split("\n")[0] for m in seen[0]] == ["Asked:", "Reply:", "Words:"]


async def test_a_hold_note_the_dropped_early_reply_took_is_owed_again(monkeypatch):
    """The early reply took the hold-ended note in llm_node; the turn is then
    skipped as answered and that reply is dropped: the note stays owed."""
    agent = waited_turn(monkeypatch, AsyncMock(return_value=True))
    agent._hold_note_unsaid = True
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(
            ChatContext(), ChatMessage(role="user", content=["Hello?"])
        )
    assert agent._hold_note_owed is True
    assert agent._hold_note_unsaid is False

    # Another line plays while the check runs: it clears the flag, yet the
    # dropped early reply never said the note.
    agent = waited_turn(monkeypatch, AsyncMock(return_value=True))
    agent._hold_note_unsaid = True

    async def line_plays_meanwhile(*_args, **_kwargs):
        agent._hold_note_unsaid = False
        return True

    monkeypatch.setattr(agent_mod, "answered_by_reply", line_plays_meanwhile)
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(
            ChatContext(), ChatMessage(role="user", content=["Hello?"])
        )
    assert agent._hold_note_owed is True


async def test_words_kept_as_answered_sit_before_the_reply_that_answered_them():
    """Kept where they were said, before the reply the caller then heard: a
    later reply reads them as answered, never as words still owed one."""
    agent = SpeechSanitizingAgent(instructions="test")
    agent._chat_ctx.add_message(role="user", content="Can I come in on Friday?")
    agent._chat_ctx.add_message(role="assistant", content=REPLY)
    words = ChatMessage(role="user", content=["Hello? Hello?"])
    short_speech.before_reply(words, agent._chat_ctx)
    agent.keep_turn(words)
    said = [item.text_content for item in agent._chat_ctx.items]
    assert said == ["Can I come in on Friday?", "Hello? Hello?", REPLY]


async def test_the_check_starts_as_the_words_pass_and_its_result_is_used(
    monkeypatch,
):
    """Started while the turn ends, so a reply to new words does not wait
    for it. Used only for the same words, reply and question."""
    calls = []

    async def check(llm, reply, words, *, asked="", before=""):
        calls.append(words)
        return True

    monkeypatch.setattr(agent_mod, "answered_by_reply", check)
    agent = waited_turn(monkeypatch, check)
    agent.speech_length._after_reply = True
    agent._words_passed("Hello?  Hello?")
    assert agent._early_check is not None
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(
            ChatContext(), ChatMessage(role="user", content=["Hello? Hello?"])
        )
    assert calls == ["Hello?  Hello?"]

    # Other words in the turn: the early result is dropped, a new check runs.
    calls.clear()
    agent = waited_turn(monkeypatch, check)
    agent.speech_length._after_reply = True
    agent._words_passed("Hello?")
    early = agent._early_check[3]
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(
            ChatContext(), ChatMessage(role="user", content=["Hello? Anyone?"])
        )
    assert calls[-1] == "Hello? Anyone?"
    await asyncio.sleep(0)
    assert early.cancelled()


def test_no_early_check_without_a_reply_or_a_model(monkeypatch):
    agent = waited_turn(monkeypatch, AsyncMock(return_value=True))
    agent.waited_words_llm = None
    agent._words_passed("Hello?")
    assert agent._early_check is None


async def test_words_that_pass_while_a_tool_runs_always_get_a_reply(monkeypatch):
    """The line said while a lookup runs ("I'm on it") does not answer
    "Hello?": that turn stops the reply that would bring the lookup's
    answer, so skipping it would leave the caller's question unanswered."""
    monkeypatch.setattr(agent_mod, "answered_by_reply", AsyncMock(return_value=True))
    found = asyncio.Event()

    @function_tool
    async def lookup() -> str:
        """Look up the order."""
        await found.wait()
        return "Friday"

    llm = ScriptedLLM(
        [("tool", "lookup", "{}"), ("text", "I'm on it."), ("text", "Friday.")],
        text_with_tool="Let me check.",
    )
    agent = SpeechSanitizingAgent(instructions="test", tools=[lookup])
    agent.waited_words_llm = lambda: object()
    async with AgentSession(llm=llm) as session:
        await session.start(agent)
        reply = session.generate_reply(user_input="When is my order due?")
        async with asyncio.timeout(5):
            while not agent._activity._background_speeches:
                await asyncio.sleep(0.01)
            agent.speech_length.set_words_waiting(1)
            agent.speech_length.on_agent_state("thinking", "speaking", 1.0)
            await session.generate_reply(instructions="Say you are on it.")
            assert last_reply_text(agent.chat_ctx).endswith("I'm on it.")
            agent._words_passed("Hello?")
            assert agent._early_check is None
            assert agent.speech_length.take_words_after_reply() is False
            found.set()
            await reply
        # Once no tool runs, words that waited are checked as usual.
        assert not agent._activity._background_speeches
        agent.speech_length.set_words_waiting(1)
        agent.speech_length.on_agent_state("thinking", "speaking", 2.0)
        agent._words_passed("Hello?")
        assert agent.speech_length.take_words_after_reply() is True


class _CutStream(LLMStream):
    async def _run(self):
        self._event_ch.send_nowait(
            ChatChunk(id="1", delta=ChoiceDelta(role="assistant", content="We open at"))
        )
        await asyncio.sleep(0.05)
        raise APIConnectionError("cut")


class _CutLLM(LLM):
    """Sends the start of a reply, then fails."""

    def chat(self, *, chat_ctx, tools=None, **_kwargs):
        return _CutStream(
            self,
            chat_ctx=chat_ctx,
            tools=tools or [],
            conn_options=APIConnectOptions(max_retry=0),
        )


class _CutOnceLLM(ScriptedLLM):
    """Its first reply fails part way; the scripted steps follow."""

    _cut = False

    def chat(self, *, chat_ctx, tools=None, **kwargs):
        if self._cut:
            return super().chat(chat_ctx=chat_ctx, tools=tools, **kwargs)
        self._cut = True
        return _CutLLM.chat(self, chat_ctx=chat_ctx, tools=tools)


async def test_words_after_a_reply_the_model_cut_always_get_a_reply(monkeypatch):
    """LiveKit saves the start of a reply whose model failed as a whole line.
    The caller still waits for the rest: "Hello?" needs a reply."""
    monkeypatch.setattr(agent_mod, "answered_by_reply", AsyncMock(return_value=True))
    agent = SpeechSanitizingAgent(instructions="test")
    agent.waited_words_llm = lambda: object()
    speech = agent.speech_length

    async with AgentSession(llm=_CutLLM()) as session:

        @session.on("error")
        def _on_error(ev):
            agent.on_session_error(ev)

        await session.start(agent)
        async with asyncio.timeout(10):
            await session.generate_reply(user_input="When do you open?")
        assert last_reply_text(agent.chat_ctx) == "We open at"
        speech.set_words_waiting(1)
        speech.on_agent_state("thinking", "speaking", 1.0)
        agent._words_passed("Hello?")
        assert agent._early_check is None
        assert speech.take_words_after_reply() is False
        # The next reply starts afresh.
        await agent.llm_node(ChatContext(), [], None)
        speech.on_agent_state("thinking", "speaking", 2.0)
        agent._words_passed("Hello?")
        assert speech.take_words_after_reply() is True


async def test_a_check_in_after_a_reply_the_model_cut_is_never_checked_against(
    monkeypatch,
):
    """The model fails part way, the caller waits, and the agent checks in
    ("Are you still there?"). That line answers nothing: "Hello?" said while
    it was written still gets the reply that answers their question."""
    monkeypatch.setattr(agent_mod, "answered_by_reply", AsyncMock(return_value=True))
    agent = SpeechSanitizingAgent(instructions="test")
    agent.waited_words_llm = lambda: object()
    speech = agent.speech_length

    async with AgentSession(llm=_CutOnceLLM([("text", "Still there?")])) as session:

        @session.on("error")
        def _on_error(ev):
            agent.on_session_error(ev)

        await session.start(agent)
        async with asyncio.timeout(10):
            await session.generate_reply(user_input="When do you open?")
            await session.generate_reply(instructions="Ask if they are there.")
        assert last_reply_text(agent.chat_ctx) == "Still there?"
        speech.set_words_waiting(1)
        speech.on_agent_state("thinking", "speaking", 1.0)
        agent._words_passed("Hello?")
        assert agent._early_check is None
        assert speech.take_words_after_reply() is False


class _Speaker(AudioOutput):
    """Plays each line at once."""

    def __init__(self):
        super().__init__(
            label="test", capabilities=AudioOutputCapabilities(pause=False)
        )
        self._played = 0.0

    async def capture_frame(self, frame):
        await super().capture_frame(frame)
        if not self._played:
            self.on_playback_started(created_at=time.time())
        self._played += frame.duration

    def flush(self):
        super().flush()
        if self._played:
            played, self._played = self._played, 0.0
            self.on_playback_finished(playback_position=played, interrupted=False)

    def clear_buffer(self):
        self.flush()


async def test_a_check_in_after_an_answer_the_voice_lost_is_never_checked_against(
    monkeypatch,
):
    """The voice fails on the whole answer, so nothing of it is heard or
    saved. The agent then checks in: "Hello?" said while that line was
    written still gets a reply, for the question nobody answered."""
    monkeypatch.setattr(agent_mod, "answered_by_reply", AsyncMock(return_value=True))
    agent = SpeechSanitizingAgent(instructions="test")
    agent.waited_words_llm = lambda: object()
    speech = agent.speech_length
    llm = ScriptedLLM([("text", "We open at eight."), ("text", "Still there?")])
    options = SessionConnectOptions(tts_conn_options=APIConnectOptions(max_retry=0))

    async with AgentSession(
        llm=llm, tts=_Voice(fails=1), conn_options=options
    ) as session:
        session.output.audio = _Speaker()

        @session.on("error")
        def _on_error(ev):
            agent.on_session_error(ev)

        await session.start(agent)
        async with asyncio.timeout(10):
            await session.generate_reply(user_input="When do you open?")
            await session.generate_reply(instructions="Ask if they are there.")
        said = [
            item.text_content
            for item in agent.chat_ctx.items
            if getattr(item, "role", None) in ("user", "assistant")
        ]
        assert said == ["When do you open?", "Still there?"]
        speech.set_words_waiting(1)
        speech.on_agent_state("thinking", "speaking", 1.0)
        agent._words_passed("Hello?")
        assert agent._early_check is None
        assert speech.take_words_after_reply() is False


def test_text_that_is_never_spoken_is_not_part_of_what_came_before():
    """The check reads the earlier lines as heard: tool syntax the voice
    drops never reaches it as something the caller heard."""
    ctx = ChatContext()
    ctx.add_message(role="assistant", content='One moment.\n{"answer": "Closed"}')
    ctx.add_message(role="user", content="And on Sunday?")
    ctx.add_message(role="assistant", content="Let me check.")
    assert said_before_asked(ctx, speech_text) == "Agent: One moment."


async def test_a_check_that_breaks_lets_the_reply_happen(monkeypatch):
    """The check is optional: an error building it neither stops speech
    recognition (``_words_passed`` runs in stt_node) nor drops the reply."""
    check = AsyncMock(return_value=True)
    agent = waited_turn(monkeypatch, check)

    def broken(*_args, **_kwargs):
        raise RuntimeError("unexpected history")

    monkeypatch.setattr(agent_mod, "last_reply_text", broken)
    agent.speech_length.set_words_waiting(1)
    agent.speech_length.on_agent_state("thinking", "speaking", 2.0)
    agent._words_passed("Hello?")
    assert agent._early_check is None
    agent.speech_length.set_words_waiting(1)
    agent.speech_length.on_agent_state("thinking", "speaking", 3.0)
    agent.speech_length.words_passed()
    words = ChatMessage(role="user", content=["Hello?"])
    await agent.on_user_turn_completed(ChatContext(), words)
    check.assert_not_awaited()
    agent.keep_turn.assert_not_called()


async def test_a_check_started_for_a_turn_that_is_not_checked_is_stopped():
    """The caller spoke on after the words passed: their turn gets a reply
    and the model call started early is cancelled, not left running."""
    agent = SpeechSanitizingAgent(instructions="test")
    started = asyncio.get_running_loop().create_future()
    agent._early_check = ("Hello?", REPLY, "", started)
    words = ChatMessage(role="user", content=["Hello? Sorry, when do you open?"])
    await agent.on_user_turn_completed(ChatContext(), words)
    assert started.cancelled()


async def test_text_after_the_words_that_waited_ends_the_check(monkeypatch):
    """Through the agent's own speech node: "Yes." joins the turn of the
    words that waited, so that turn is not checked and gets its reply."""
    check = AsyncMock(return_value=True)
    agent = waited_turn(monkeypatch, check)
    assert agent.speech_length.words_after_reply is True

    async def events(*_args):
        yield SimpleNamespace(
            type=SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[SimpleNamespace(text="Yes.")],
        )

    monkeypatch.setattr(agent_mod.Agent.default, "stt_node", events)
    assert len([e async for e in agent.stt_node(None, None)]) == 1
    words = ChatMessage(role="user", content=["Hello? Yes."])
    await agent.on_user_turn_completed(ChatContext(), words)
    check.assert_not_awaited()
    agent.keep_turn.assert_not_called()
