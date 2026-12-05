"""Phone menus must not unlock speech merely because another prompt starts."""

import asyncio
import contextlib
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import classify
from hailhq.voicebot.agent import SpeechSanitizingAgent
from hailhq.voicebot.ivr import (
    MENU_LOOP_INSTRUCTIONS,
    MENU_SILENCE_INSTRUCTIONS,
    CallSession,
    MenuPrompts,
    PhoneMenu,
    classify_remote_speech,
    try_classify_remote_speech,
)
from livekit.agents import Agent, AgentSession, StopResponse
from livekit.agents.llm import ChatContext, ChatMessage, function_tool
from livekit.agents.voice import UserInputTranscribedEvent
from livekit.agents.voice.agent_activity import AgentActivity
from livekit.agents.voice.amd import AMDCategory
from livekit.agents.voice.ivr import IVRActivity

from ._fakes import FakeLLM
from .test_pickup import Classifier


async def chunks(text):
    yield text


async def test_menu_narration_never_reaches_tts(monkeypatch):
    agent = SpeechSanitizingAgent(instructions="test")
    agent.phone_menu = SimpleNamespace(active=True)
    monkeypatch.setattr(Agent.default, "tts_node", lambda _, text, settings: text)
    audio_input = await agent.tts_node(
        chunks("The menu wants a booking number. I'll enter it."), None
    )
    spoken = "" if audio_input is None else "".join([x async for x in audio_input])
    assert spoken == ""


async def test_every_menu_generation_receives_navigation_rules(monkeypatch):
    llm = FakeLLM(reply="...")
    llm.chat = Mock(wraps=llm.chat)

    async def send_dtmf(digits: str) -> str:
        return "ok"

    agent = SpeechSanitizingAgent(
        instructions="Check an existing reservation.",
        tools=[function_tool(send_dtmf, name="send_dtmf")],
    )
    agent.phone_menu = SimpleNamespace(active=True, checking=False, can_navigate=True)
    async with AgentSession(llm=llm) as session:
        await session.start(agent=agent)
        # Explicit generations also cover SDK silence/loop checks and tool followups.
        for _ in range(2):
            await session.run(user_input="")
        assert llm.chat.call_count == 2
        for call in llm.chat.call_args_list:
            instructions = "\n".join(
                m.text_content or "" for m in call.kwargs["chat_ctx"].messages()
            )
            assert "Wait for the complete menu" in instructions
            assert "Do not narrate" in instructions


async def test_menu_generation_without_send_dtmf_names_no_tool():
    """A call that cannot press keys gets the no-keys menu rules."""
    llm = FakeLLM(reply="...")
    llm.chat = Mock(wraps=llm.chat)
    agent = SpeechSanitizingAgent(instructions="Check an existing reservation.")
    agent.phone_menu = SimpleNamespace(active=True, checking=False, can_navigate=True)
    async with AgentSession(llm=llm) as session:
        await session.start(agent=agent)
        await session.run(user_input="")
        instructions = "\n".join(
            m.text_content or ""
            for m in llm.chat.call_args_list[0].kwargs["chat_ctx"].messages()
        )
        assert "cannot press keys" in instructions
        assert "send_dtmf" not in instructions


async def test_next_recorded_prompt_does_not_mean_person_detected(monkeypatch):
    from .test_amd import _FakeAmdSession

    session = _FakeAmdSession()
    session.llm = Classifier('{"label":"machine-ivr"}')
    agent = SpeechSanitizingAgent(instructions="test")
    agent.update_chat_ctx = AsyncMock()
    events = []

    async def write(call_id, kind, payload):
        events.append(kind)

    monkeypatch.setattr(agent_mod, "write_call_event", write)
    tasks = set()
    agent_mod.arm_deferred_greeting(
        session,
        {},
        UUID(int=1),
        tasks,
        agent=agent,
        on_machine=AsyncMock(),
        classifier=session.llm,
    )
    session.emit_keypress()
    await agent.on_user_turn_completed(
        ChatContext(),
        ChatMessage(role="user", content=["To book a new vacation, press one."]),
    )
    await asyncio.gather(*list(tasks))
    assert "person_detected" not in events
    assert session.say_calls == []


def menu_for(label):
    outcomes = []

    async def human(text):
        outcomes.append(("human", text))

    async def machine(category):
        outcomes.append(("machine", category.value))

    return (
        PhoneMenu(
            Classifier(json.dumps({"label": label})), on_human=human, on_machine=machine
        ),
        outcomes,
    )


@pytest.mark.parametrize(
    "text",
    [
        "To book a new vacation, press one.",
        "For help with an existing reservation, press two.",
        "Please stay on the line for a vacation expert.",
    ],
)
async def test_recorded_menu_and_hold_stay_silent(text):
    menu, outcomes = menu_for("machine-ivr")
    await menu.observe(text)
    assert menu.active
    assert outcomes == []


@pytest.mark.parametrize("text", ["Hello, reception.", "Bona tarda, recepció, digui?"])
async def test_classified_live_greeting_releases_once_without_a_keypress(text):
    menu, outcomes = menu_for("human")
    await menu.observe(text)
    await menu.observe(text)
    assert not menu.active
    assert outcomes == [("human", text)]


@pytest.mark.parametrize("label", ["machine-vm", "machine-unavailable"])
async def test_machine_reached_after_menu_ends_without_a_greeting(label):
    menu, outcomes = menu_for(label)
    await menu.observe("Please leave a message after the tone.")
    assert outcomes == [("machine", label)]
    assert menu.active


@pytest.mark.parametrize("args", ['{"label":"uncertain"}', '{"label":"bogus"}', "{}"])
async def test_unconfirmed_or_bad_classifier_output_never_unlocks_speech(args):
    menu, outcomes = menu_for("human")
    menu.llm.args = args
    await menu.observe("Hello")
    assert menu.active
    assert not menu.checking
    assert outcomes == []


async def test_classifier_error_does_not_unlock_or_hang_up():
    menu, outcomes = menu_for("human")
    menu.llm.chat = Mock(side_effect=RuntimeError("provider failed"))
    await menu.observe("Hello")
    assert menu.active
    assert outcomes == []


async def test_classifier_timeout_is_bounded(monkeypatch):

    menu, outcomes = menu_for("human")
    entered = asyncio.Event()

    class SlowStream:
        async def __aenter__(self):
            return self

        async def collect(self):
            entered.set()
            await asyncio.Future()

        async def __aexit__(self, *args):
            pass

    menu.llm.chat = lambda **kwargs: SlowStream()
    monkeypatch.setattr(classify, "CLASSIFY_TIMEOUT_SECONDS", 0.01)
    result = await asyncio.wait_for(menu.observe("Hello"), 0.2)
    assert entered.is_set()
    assert result == AMDCategory.UNCERTAIN
    assert menu.active and not menu.checking
    assert outcomes == []


async def test_aclose_waits_for_a_running_check(monkeypatch):
    """The caller closes the classifier after aclose: never under a check."""
    from hailhq.voicebot import ivr

    menu, _outcomes = menu_for("human")
    entered, finish = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await finish.wait()
        return AMDCategory.MACHINE_IVR

    monkeypatch.setattr(ivr, "classify_remote_speech", slow)
    check = asyncio.create_task(menu.observe("For sales, press one."))
    await entered.wait()
    closing = asyncio.create_task(menu.aclose())
    await asyncio.sleep(0.01)
    assert not closing.done()
    finish.set()
    await asyncio.wait_for(closing, 1)
    assert check.done()


async def test_aclose_stops_new_checks_and_drops_a_running_verdict(monkeypatch):
    """Shutdown: a check that ends after aclose starts greets nobody, and no
    new check or greeting timer starts."""
    from hailhq.voicebot import ivr

    menu, outcomes = menu_for("human")
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def slow(*args, **kwargs):
        calls.append(args)
        entered.set()
        await finish.wait()
        return AMDCategory.HUMAN

    monkeypatch.setattr(ivr, "classify_remote_speech", slow)
    check = asyncio.create_task(menu.observe("Hello?"))
    await entered.wait()
    closing = asyncio.create_task(menu.aclose())
    await asyncio.sleep(0)
    assert not menu.active
    assert await menu.observe("Hello again?") == AMDCategory.UNCERTAIN
    menu.finished_speaking()
    menu.transcript_progress("Hello")
    assert menu._timeout_task is None
    finish.set()
    await asyncio.wait_for(closing, 1)
    assert await check == AMDCategory.UNCERTAIN
    assert len(calls) == 1
    assert outcomes == []


async def test_cancellation_cannot_release_greeting(monkeypatch):
    from hailhq.voicebot import ivr

    menu, outcomes = menu_for("human")
    entered = asyncio.Event()

    async def pending(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(ivr, "classify_remote_speech", pending)
    task = asyncio.create_task(menu.observe("Hello"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert menu.active and not menu.checking
    assert outcomes == []


async def test_empty_speech_never_calls_classifier():
    menu, outcomes = menu_for("human")
    await menu.observe("   ")
    assert menu.llm.calls == []
    assert outcomes == []


async def test_menu_turn_classification_uses_earlier_speech_as_context_only():
    menu, _ = menu_for("machine-ivr")
    await menu.observe("Welcome to Delta Vacations.")
    await menu.observe("To book a new vacation, press one.")
    request = menu.llm.calls[-1]
    messages = list(request["chat_ctx"].messages())
    assert messages[-2].text_content == "Earlier speech:\nWelcome to Delta Vacations."
    assert (
        messages[-1].text_content
        == "Latest speech:\nTo book a new vacation, press one."
    )
    assert request["conn_options"].max_retry == 0
    assert request["conn_options"].timeout == 10.0
    assert request["tool_choice"] == "required"


async def test_missing_classifier_is_uncertain():
    assert await classify_remote_speech(None, "Welcome") == AMDCategory.UNCERTAIN


async def test_failed_check_gives_no_verdict():
    """The unavailable recheck tells a failure apart from an unsure answer."""
    assert await try_classify_remote_speech(None, "Welcome") is None
    assert (
        await try_classify_remote_speech(
            Classifier(json.dumps({"label": "human"})), " "
        )
        is None
    )
    failing = Classifier(json.dumps({"label": "human"}))
    failing.chat = Mock(side_effect=RuntimeError("down"))
    assert await try_classify_remote_speech(failing, "Welcome") is None
    assert (
        await try_classify_remote_speech(
            Classifier(json.dumps({"label": "uncertain"})), "Welcome"
        )
        == AMDCategory.UNCERTAIN
    )


async def test_new_remote_speech_discards_a_pending_human_verdict(monkeypatch):
    from hailhq.voicebot import ivr

    menu, outcomes = menu_for("human")
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await finish.wait()
        return AMDCategory.HUMAN

    monkeypatch.setattr(ivr, "classify_remote_speech", delayed)
    task = asyncio.create_task(menu.observe("Hello"))
    await entered.wait()
    menu.invalidate()
    finish.set()
    assert await task == AMDCategory.UNCERTAIN
    assert menu.active and not menu.checking
    assert not menu.can_navigate
    assert outcomes == []


async def test_silent_menu_narration_is_not_written_as_spoken_transcript(monkeypatch):
    from .test_amd import _FakeAmdSession

    events = []

    async def write(call_id, kind, payload):
        events.append((kind, payload))

    monkeypatch.setattr(agent_mod, "write_call_event", write)
    session = _FakeAmdSession()
    tasks = agent_mod.attach_event_handlers(
        session, UUID(int=1), speech_allowed=lambda: False
    )
    message = ChatMessage(role="assistant", content=["Pressing two now."])
    for handler in session.handlers["conversation_item_added"]:
        handler(SimpleNamespace(item=message))
    await asyncio.gather(*list(tasks))
    assert not [event for event in events if event[0] == "agent_turn"]


async def test_database_marker_cannot_delay_the_human_greeting(monkeypatch):
    from .test_amd import _FakeAmdSession

    session = _FakeAmdSession()
    agent = SpeechSanitizingAgent(instructions="test")
    finish = asyncio.Event()

    async def slow_write(*args):
        await finish.wait()

    monkeypatch.setattr(agent_mod, "write_call_event", slow_write)
    tasks = set()
    agent_mod.arm_deferred_greeting(
        session,
        {},
        UUID(int=1),
        tasks,
        agent=agent,
        on_machine=AsyncMock(),
        classifier=session.llm,
    )
    turn = asyncio.create_task(
        agent.on_user_turn_completed(
            ChatContext(), ChatMessage(role="user", content=["Hello, reception."])
        )
    )
    try:
        done, _ = await asyncio.wait([turn], timeout=0.2)
        assert turn in done, "The greeting waited on the database marker"
        assert session.say_calls
    finally:
        finish.set()
        with pytest.raises(StopResponse):
            await turn
        await asyncio.gather(*list(tasks))


def greeting_menu(monkeypatch, llm=None):
    from hailhq.voicebot import ivr

    monkeypatch.setattr(ivr, "GREET_TIMEOUT_SECONDS", 0.01)
    greeted = asyncio.Event()

    async def human(text):
        greeted.set()

    menu = PhoneMenu(llm, on_human=AsyncMock(side_effect=human), on_machine=AsyncMock())
    return menu, greeted


async def test_untranscribed_speech_greets_after_a_bounded_wait(monkeypatch):
    """Uncertain is treated as a person; only a machine verdict hangs up."""
    menu, greeted = greeting_menu(monkeypatch)
    try:
        menu.pressed_keys()
        menu.heard_speech()  # A person in a language STT does not transcribe.
        menu.finished_speaking()
        await asyncio.wait_for(greeted.wait(), 0.2)
        assert not menu.active
        menu.on_human.assert_awaited_once_with("")
        menu.on_machine.assert_not_awaited()
    finally:
        await menu.aclose()


async def test_untranscribed_speech_lets_the_menu_reply_again(monkeypatch):
    menu, _ = greeting_menu(monkeypatch)
    try:
        menu.heard_speech()
        assert not menu.can_navigate
        # An empty transcript never reaches observe().
        menu.finished_speaking()
        assert menu.can_navigate
    finally:
        await menu.aclose()


async def test_untranscribed_audio_after_hold_announcement_does_not_greet(
    monkeypatch,
):
    menu, greeted = greeting_menu(monkeypatch, Classifier('{"label":"machine-ivr"}'))
    try:
        await menu.observe("Please hold for the next available agent.")
        for _ in range(2):  # Hold music and clicks: VAD speech, no transcript.
            menu.heard_speech()
            menu.finished_speaking()
            await asyncio.sleep(0.03)
        assert not greeted.is_set()
        assert menu.active and menu.can_navigate
    finally:
        await menu.aclose()


async def test_untranscribed_audio_after_pickup_menu_does_not_greet(monkeypatch):
    """The menu exists because the pickup was a recorded menu or hold line."""
    menu, greeted = greeting_menu(monkeypatch)
    try:
        menu.heard_speech()
        menu.finished_speaking()
        await asyncio.sleep(0.03)
        assert not greeted.is_set()
        assert menu.active
    finally:
        await menu.aclose()


async def test_hold_music_during_classification_does_not_greet(monkeypatch):
    from hailhq.voicebot import ivr

    menu, greeted = greeting_menu(monkeypatch)
    menu.pressed_keys()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await finish.wait()
        return AMDCategory.MACHINE_IVR

    monkeypatch.setattr(ivr, "classify_remote_speech", delayed)
    try:
        task = asyncio.create_task(menu.observe("Please hold."))
        await entered.wait()
        menu.heard_speech()  # Hold music starts before the verdict returns.
        finish.set()
        assert await task == AMDCategory.UNCERTAIN
        menu.finished_speaking()
        await asyncio.sleep(0.03)
        assert not greeted.is_set()
        assert menu.active
    finally:
        await menu.aclose()


async def test_keypress_after_menu_lets_untranscribed_speech_greet(monkeypatch):
    menu, greeted = greeting_menu(monkeypatch, Classifier('{"label":"machine-ivr"}'))
    try:
        await menu.observe("For reception, press one.")
        menu.pressed_keys()
        menu.heard_speech()  # A person in a language STT does not transcribe.
        menu.finished_speaking()
        await asyncio.wait_for(greeted.wait(), 0.2)
    finally:
        await menu.aclose()


async def test_long_menu_with_transcription_progress_never_hits_missing_text_deadline(
    monkeypatch,
):
    menu, greeted = greeting_menu(monkeypatch, Classifier('{"label":"machine-ivr"}'))
    try:
        menu.heard_speech()
        await asyncio.sleep(0.03)  # A menu longer than the missing-text deadline.
        assert not greeted.is_set()
        menu.transcript_progress("Welcome. For a new booking, press one.")
        menu.finished_speaking()
        await menu.observe("Welcome. For a new booking, press one.")
        await asyncio.sleep(0.03)
        assert not greeted.is_set()
        assert menu.active
    finally:
        await menu.aclose()


async def test_interim_without_completed_turn_still_greets_after_speech_ends(
    monkeypatch,
):
    menu, greeted = greeting_menu(monkeypatch)
    try:
        menu.pressed_keys()
        menu.heard_speech()
        menu.transcript_progress("Welcome to")
        menu.finished_speaking()
        await asyncio.wait_for(greeted.wait(), 0.2)
        menu.on_machine.assert_not_awaited()
    finally:
        await menu.aclose()


async def test_late_transcript_cannot_cancel_or_repeat_an_initiated_greeting(
    monkeypatch,
):
    from hailhq.voicebot import ivr

    monkeypatch.setattr(ivr, "GREET_TIMEOUT_SECONDS", 0.01)
    started, finish = asyncio.Event(), asyncio.Event()
    completed = []

    async def greet(text):
        started.set()
        await finish.wait()
        completed.append(text)

    menu = PhoneMenu(
        Classifier('{"label":"human"}'), on_human=greet, on_machine=AsyncMock()
    )
    try:
        # No transcript arrives after the speech ends.
        menu.pressed_keys()
        menu.heard_speech()
        menu.finished_speaking()
        await asyncio.wait_for(started.wait(), 0.2)
        menu.heard_speech()
        menu.transcript_progress("Hello, reception.")
        await menu.observe("Hello, reception.")
        finish.set()
        await asyncio.sleep(0)
        assert completed == [""]
        assert menu.llm.calls == []
    finally:
        finish.set()
        await menu.aclose()


async def test_valid_transcript_cancels_the_missing_speech_deadline(monkeypatch):
    menu, greeted = greeting_menu(monkeypatch, Classifier('{"label":"machine-ivr"}'))
    try:
        menu.heard_speech()
        await menu.observe("For an existing reservation, press two.")
        await asyncio.sleep(0.03)
        assert menu.can_navigate
        assert not greeted.is_set()
    finally:
        await menu.aclose()


async def test_late_progress_after_uncertain_verdict_still_greets(monkeypatch):
    menu, greeted = greeting_menu(monkeypatch, Classifier('{"label":"uncertain"}'))
    try:
        await menu.observe("Hello")
        menu.transcript_progress("Hello there")
        await asyncio.wait_for(greeted.wait(), 0.2)
        menu.on_human.assert_awaited_once_with("")
    finally:
        await menu.aclose()


async def test_failed_greeting_after_unconfirmed_speech_never_hangs_up(
    monkeypatch,
):
    from hailhq.voicebot import ivr

    from .test_amd import _FakeAmdSession

    monkeypatch.setattr(ivr, "GREET_TIMEOUT_SECONDS", 0.01)
    failed = asyncio.Event()

    async def speak(session, metadata, **kwargs):
        failed.set()
        raise RuntimeError("tts failed")

    async def write(*args):
        pass

    monkeypatch.setattr(agent_mod, "speak_greeting", speak)
    monkeypatch.setattr(agent_mod, "write_call_event", write)
    agent = SpeechSanitizingAgent(instructions="test")
    on_machine = AsyncMock()
    agent_mod.arm_deferred_greeting(
        _FakeAmdSession(),
        {},
        UUID(int=1),
        set(),
        agent=agent,
        on_machine=on_machine,
        classifier=_FakeAmdSession().llm,
    )
    try:
        agent.phone_menu.pressed_keys()
        agent.phone_menu.heard_speech()
        agent.phone_menu.finished_speaking()
        await asyncio.wait_for(failed.wait(), 0.2)
        await asyncio.sleep(0)
        on_machine.assert_not_awaited()
        assert not agent.phone_menu.active
    finally:
        await agent.phone_menu.aclose()


async def test_menu_keypress_reaches_the_phone_menu(monkeypatch):
    from .test_amd import _FakeAmdSession

    session = _FakeAmdSession()
    agent = SpeechSanitizingAgent(instructions="test")
    agent_mod.arm_deferred_greeting(
        session,
        {},
        UUID(int=1),
        set(),
        agent=agent,
        on_machine=AsyncMock(),
        classifier=session.llm,
    )
    agent.phone_menu._recorded = True
    session.emit_keypress("other_tool")
    assert agent.phone_menu._recorded
    session.emit_keypress()
    assert not agent.phone_menu._recorded


async def _greet_with(monkeypatch, agent, speak):
    from .test_amd import _FakeAmdSession

    async def write(*args):
        pass

    monkeypatch.setattr(agent_mod, "write_call_event", write)
    monkeypatch.setattr(agent_mod, "speak_greeting", speak)
    greeted = []
    agent_mod.arm_deferred_greeting(
        _FakeAmdSession(),
        {},
        UUID(int=1),
        set(),
        on_greeted=lambda: greeted.append(True),
        agent=agent,
        on_machine=AsyncMock(),
        classifier=_FakeAmdSession().llm,
    )
    # The opening answers the person, so the turn loop's reply is stopped.
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(
            ChatContext(), ChatMessage(role="user", content=["Hello, reception."])
        )
    return greeted


async def test_person_on_a_menu_is_answered_by_the_opening(monkeypatch):
    """The turn loop's own reply would follow the greeting just said, so it
    is stopped. The opening answers the person's words instead."""
    agent = SpeechSanitizingAgent(instructions="test")
    spoken = []

    async def speak(session, metadata, **kwargs):
        spoken.append(kwargs)
        kwargs["on_opened"]()

    assert await _greet_with(monkeypatch, agent, speak) == [True]
    assert spoken[0]["pickup_transcript"] == "Hello, reception."
    # Words the person starts saying now are kept.
    assert spoken[0]["clear_pickup_turn"] is False
    # StopResponse drops the turn, so the greeting keeps it in the history.
    assert [m.text_content for m in agent.chat_ctx.messages()] == ["Hello, reception."]


class _Knowledge:
    """A knowledge base that records what it was asked."""

    def __init__(self):
        self.asked = []

    async def context_for(self, text):
        self.asked.append(text)
        return "Reference: tables for two are held for 15 minutes."


async def _person_after_menu(monkeypatch, metadata, knowledge=None):
    """Drive a real session: a person answers after a phone menu."""
    requests = []

    class Recording(FakeLLM):
        def chat(self, **kwargs):
            requests.append(kwargs["chat_ctx"].copy())
            return super().chat(**kwargs)

    async def write(*args):
        pass

    monkeypatch.setattr(agent_mod, "write_call_event", write)
    agent = SpeechSanitizingAgent(instructions="test", knowledge=knowledge)
    reply = "We have a table at eight."
    async with AgentSession(llm=Recording(reply=reply)) as session:
        await session.start(agent=agent)
        agent_mod.arm_deferred_greeting(
            session,
            metadata,
            UUID(int=1),
            set(),
            agent=agent,
            on_machine=AsyncMock(),
            classifier=Classifier('{"label":"human"}'),
        )
        with pytest.raises(StopResponse):
            await agent.on_user_turn_completed(
                ChatContext(), ChatMessage(role="user", content=["Hello, reception."])
            )

        async def answered():
            while reply not in [m.text_content for m in agent.chat_ctx.messages()]:
                await asyncio.sleep(0.01)

        # Long enough for a queued reply to run; none is expected with a
        # first message.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(answered(), 1)
        history = [
            (m.role, m.text_content)
            for m in agent.chat_ctx.messages()
            if m.role != "system"
        ]
        # The session's own history (its report) has the person's turn too.
        assert "Hello, reception." in [
            m.text_content for m in session.history.messages()
        ]
    return requests, history


async def test_opening_after_a_menu_ends_on_a_user_turn(monkeypatch):
    """Claude 4.6 and later reject a request that ends on an assistant turn.
    The one request after the greeting ends on the opening's instructions,
    with no trailing turn added by any provider plugin."""
    requests, history = await _person_after_menu(monkeypatch, {"org_name": "Acme"})
    assert len(requests) == 1
    messages, _ = requests[0].to_provider_format("anthropic")
    assert messages[-1]["role"] == "user"
    assert "Hello, reception." in messages[-1]["content"][-1]["text"]
    # The person spoke before the greeting, and the history says so.
    assert [role for role, _ in history] == ["user", "assistant", "assistant"]
    assert history[0][1] == "Hello, reception."


async def test_opening_after_a_menu_looks_up_what_the_person_said(monkeypatch):
    """The opening's request holds the person's words, so the knowledge base
    answers them, as it would for a normal reply."""
    knowledge = _Knowledge()
    requests, _ = await _person_after_menu(
        monkeypatch, {"org_name": "Acme"}, knowledge=knowledge
    )
    assert knowledge.asked == ["Hello, reception."]
    assert "Hello, reception." in [m.text_content for m in requests[0].messages()]


def test_kept_turns_use_livekits_own_path():
    """keep_turn reports through the session's private item hook, as LiveKit
    does for a turn it does not answer."""
    assert callable(getattr(AgentSession, "_conversation_item_added", None))
    assert isinstance(AgentActivity.session, property)


async def test_closed_session_does_not_break_the_turn_hook(monkeypatch):
    """After a hang-up the agent has no activity: the hook still drops the
    turn quietly, without patching the session."""

    async def speak(session, metadata, **kwargs):
        kwargs["on_opened"]()

    agent = SpeechSanitizingAgent(instructions="test")
    assert agent._activity is None
    assert await _greet_with(monkeypatch, agent, speak) == [True]


async def test_first_message_after_a_menu_is_the_only_reply(monkeypatch):
    """A first message is the opening, as on any other call: the agent then
    waits for the person instead of speaking a second time."""
    requests, history = await _person_after_menu(
        monkeypatch, {"org_name": "Acme", "first_message": "Hi, about your table."}
    )
    assert requests == []
    assert [role for role, _ in history] == ["user", "assistant"]
    assert history[0][1] == "Hello, reception."


async def test_failed_deferred_greeting_does_not_escape_the_turn_hook(monkeypatch):
    agent = SpeechSanitizingAgent(instructions="test")

    async def speak(session, metadata, **kwargs):
        kwargs["on_opened"]()
        raise RuntimeError("session closed")

    greeted = await _greet_with(monkeypatch, agent, speak)
    assert greeted == []
    assert not agent._opening_pending


async def _timer_greeting(monkeypatch, metadata, *, said_over_greeting=None):
    from hailhq.voicebot import ivr

    from .test_amd import _FakeAmdSession

    async def write(*args):
        pass

    monkeypatch.setattr(ivr, "GREET_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(agent_mod, "write_call_event", write)
    session = _FakeAmdSession()
    session.llm = Classifier('{"label":"uncertain"}')
    agent = SpeechSanitizingAgent(instructions="test")
    agent.update_chat_ctx = AsyncMock()
    greeted = asyncio.Event()
    if said_over_greeting:

        def say(text, *, allow_interruptions=True):
            session.say_calls.append(text)
            agent._held_words.append(said_over_greeting)

            async def done():
                return None

            return done()

        session.say = say
    agent_mod.arm_deferred_greeting(
        session,
        metadata,
        UUID(int=1),
        set(),
        on_greeted=greeted.set,
        agent=agent,
        on_machine=AsyncMock(),
        classifier=session.llm,
    )
    try:
        agent.phone_menu.pressed_keys()
        await agent.on_user_turn_completed(
            ChatContext(), ChatMessage(role="user", content=["Hello?"])
        )
        await asyncio.wait_for(greeted.wait(), 0.2)
    finally:
        await agent.phone_menu.aclose()
    return session


async def test_timer_greeting_answers_the_speech_that_started_the_wait(monkeypatch):
    # No disclosure and no first_message: the timer must not greet in silence.
    session = await _timer_greeting(monkeypatch, {"ai_disclosure": False})
    assert session.say_calls == []
    assert len(session.replies) == 1
    assert '"Hello?"' in session.replies[0]


async def test_timer_greeting_answers_words_said_over_the_greeting(monkeypatch):
    session = await _timer_greeting(
        monkeypatch, {"org_name": "Acme"}, said_over_greeting="Who is this?"
    )
    assert session.say_calls
    assert len(session.replies) == 1
    assert "Hello?" in session.replies[0]
    assert "Who is this?" in session.replies[0]


async def test_menu_check_never_uses_the_call_chain():
    """The call's chain starts with Sonnet 5.5, which rejects a forced tool.
    With no classifier, the menu check is skipped (speech stays uncertain)."""
    from .test_amd import _FakeAmdSession

    session = _FakeAmdSession()
    agent = SpeechSanitizingAgent(instructions="test")
    agent_mod.arm_deferred_greeting(
        session,
        {},
        UUID(int=1),
        set(),
        agent=agent,
        on_machine=AsyncMock(),
        classifier=None,
    )
    try:
        assert agent.phone_menu.llm is None
        assert await agent.phone_menu.observe("Hello?") == AMDCategory.UNCERTAIN
    finally:
        await agent.phone_menu.aclose()


async def _menu_prompt(session_cls, prompt):
    """A real session where the agent's own turn is last when LiveKit's
    phone-menu helper asks for a reply. Returns the model requests."""
    requests = []

    class Recording(FakeLLM):
        def chat(self, **kwargs):
            requests.append(kwargs["chat_ctx"].copy())
            return super().chat(**kwargs)

    async with session_cls(llm=Recording(reply="One moment.")) as session:
        await session.start(agent=Agent(instructions="test"))
        await session.say(
            "Hi, this is the assistant of Sam Lee, calling to move a booking."
        )
        await session._start_ivr_detection()
        prompt(session)

        async def asked():
            while not requests:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(asked(), 2)
        # A second request would come within this time.
        await asyncio.sleep(0.2)
    return requests


def _silence(session):
    # The helper's own timer, run now instead of after 5 s of silence.
    session._ivr_activity._debounced_silence.run()


def _loop(session):
    for _ in range(5):
        session.emit(
            "user_input_transcribed",
            UserInputTranscribedEvent(
                transcript="For bookings, press one. For opening hours, press two.",
                is_final=True,
            ),
        )


@pytest.mark.parametrize(
    "prompt,reason",
    [(_silence, MENU_SILENCE_INSTRUCTIONS), (_loop, MENU_LOOP_INSTRUCTIONS)],
)
async def test_menu_prompts_end_on_a_user_turn(prompt, reason):
    """LiveKit's phone-menu helper asks for a reply after 5 s of silence and
    when the menu repeats itself, with no reason. The request then ends on
    the agent's own turn, which Claude 4.6 and later reject. On a call
    session each one gives its reason, so it ends on a user turn."""
    requests = await _menu_prompt(CallSession, prompt)
    assert len(requests) == 1
    messages, _ = requests[0].to_provider_format("anthropic")
    assert messages[-1]["role"] == "user"
    assert reason in messages[-1]["content"][-1]["text"]


@pytest.mark.parametrize("prompt", [_silence, _loop])
async def test_livekits_own_menu_prompts_end_on_the_agents_turn(prompt):
    """Why CallSession exists: on a plain session the same request ends on
    the agent's own turn. When LiveKit gives these prompts a reason, this
    test fails and CallSession can go."""
    requests = await _menu_prompt(AgentSession, prompt)
    messages, _ = requests[0].to_provider_format("anthropic")
    assert messages[-1]["role"] == "assistant"


async def test_call_session_keeps_the_menu_helper():
    """The keypad tool is added and the helper sits where LiveKit keeps it,
    so code that closes it (``session._ivr_activity.aclose()``) still works."""
    async with CallSession(llm=FakeLLM()) as session:
        await session.start(agent=Agent(instructions="test"))
        await session._start_ivr_detection()
        helper = session._ivr_activity
        assert isinstance(helper, MenuPrompts)
        keypad = [t.id for t in helper.tools]
        assert keypad
        assert set(keypad) <= {t.id for t in session.tools}
        # A second start keeps the first helper, as in LiveKit.
        await session._start_ivr_detection()
        assert session._ivr_activity is helper
        await helper.aclose()


def test_menu_prompts_follow_livekits_helper():
    """MenuPrompts and CallSession copy small private parts of livekit-agents
    1.8.10. Fail when they move."""
    start = inspect.getsource(AgentSession._start_ivr_detection)
    for part in (
        "self._ivr_activity = IVRActivity(self)",
        "self._tools.extend(self._ivr_activity.tools)",
        "await self._ivr_activity.start()",
        "self._ivr_activity._on_user_input_transcribed(",
    ):
        assert part in start
    assert "self._session.generate_reply()" in inspect.getsource(
        IVRActivity._on_silence_detected
    )
    loop = inspect.getsource(IVRActivity._on_user_input_transcribed)
    for part in (
        "self._loop_detector.add_chunk(ev.transcript)",
        "self._loop_detector.check_loop_detection()",
        "self._session.generate_reply(allow_interruptions=False)",
        "self._loop_detector.reset()",
    ):
        assert part in loop
