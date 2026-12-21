"""The agent stays quiet on hold, and only speaks up for a reason."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.core import prompts
from hailhq.core.agent_tools.spec import ToolContext
from hailhq.core.agent_tools.wait_for_other_party import SPEC as WAIT_SPEC
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import amd
from hailhq.voicebot import hold as hold_mod
from hailhq.voicebot.agent import HoldClassifier, SpeechSanitizingAgent, own_classifier
from hailhq.voicebot.classify import classify_speech
from hailhq.voicebot.hold import (
    AUTO_CHECK_IN,
    AUTO_HOLD_SECONDS,
    CHECK_IN,
    HOLD_ENDED_NOTE,
    HOLD_SECONDS,
    HOLD_SPEECH_PROMPT,
    MUSIC_SECONDS,
    Hold,
    HoldSpeech,
)
from hailhq.voicebot.recovery import ConversationRecovery
from livekit.agents import Agent, StopResponse
from livekit.agents.llm import (
    ChatChunk,
    ChatContext,
    ChatMessage,
    ChoiceDelta,
    FunctionToolCall,
    LLMStream,
)
from livekit.agents.llm import utils as llm_utils
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS
from livekit.agents.voice.amd import AMDCategory

from ._fakes import FakeLLM


class Session:
    def __init__(self):
        self.agent_state = "listening"
        self.handlers = {}
        self.generate_reply = Mock()
        self.clear_user_turn = Mock()
        self.commit_user_turn = Mock()

    def on(self, event):
        def register(callback):
            self.handlers.setdefault(event, []).append(callback)
            return callback

        return register

    def emit(self, event, **kwargs):
        for callback in self.handlers.get(event, []):
            callback(SimpleNamespace(**kwargs))


@pytest.fixture
def line(monkeypatch):
    monkeypatch.setattr(hold_mod, "GAP_SECONDS", 0.5)
    session = Session()
    now = [0.0]
    classifier = Mock()
    held = Hold(session, classifier=lambda: classifier, clock=lambda: now[0])
    return held, session, now, classifier


def speak(session, now, seconds, *, words="", pause=1.0):
    session.emit("user_state_changed", new_state="speaking")
    if words:
        session.emit("user_input_transcribed", transcript=words, is_final=True)
    now[0] += seconds
    session.emit("user_state_changed", new_state="listening")
    now[0] += pause


def allow_music_holds(held, session):
    """Music may start a hold: the call allows it, and the agent finished
    its first turn (the greeting)."""
    held.can_auto_hold = lambda: True
    session.emit("agent_state_changed", old_state="speaking", new_state="listening")


async def settle():
    # Longer than the patched GAP_SECONDS (real time: the wait is a sleep).
    await asyncio.sleep(0.6)


async def test_wait_tool_starts_the_hold_and_asks_for_no_reply():
    started = AsyncMock(return_value=True)
    ctx = ToolContext(
        call_id=None, organization_id=None, api=None, hangup=None, send_dtmf=None
    )
    ctx.hold = started
    assert await WAIT_SPEC.execute(ctx, {}) is None
    started.assert_awaited_once()
    assert WAIT_SPEC.on_every_call
    assert not WAIT_SPEC.waits_for_speech


async def test_silence_checks_in_every_hold_length_and_keeps_holding(line):
    """They asked us to wait: a check-in every two minutes of silence, and
    the hold goes on until they speak."""
    held, session, now, _ = line
    await held.start()
    now[0] = HOLD_SECONDS - 1
    held.check()
    session.generate_reply.assert_not_called()
    assert held.active
    now[0] = HOLD_SECONDS
    held.check()
    session.generate_reply.assert_called_once_with(
        instructions=CHECK_IN, tool_choice="none"
    )
    assert held.active
    now[0] = HOLD_SECONDS * 2 - 1
    held.check()
    assert session.generate_reply.call_count == 1
    now[0] = HOLD_SECONDS * 2
    held.check()
    assert session.generate_reply.call_count == 2
    assert held.active
    await held.aclose()


async def test_music_keeps_the_hold_and_restarts_the_silence_clock(line):
    held, session, now, _ = line
    await held.start()
    now[0] = HOLD_SECONDS - 5
    speak(session, now, MUSIC_SECONDS)
    await settle()
    # Later short wordless bursts in the same hold are music too.
    speak(session, now, 3, pause=0)
    await settle()
    assert held.active
    now[0] += HOLD_SECONDS - 1
    held.check()
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_sound_without_words_keeps_the_hold_quiet(line):
    """A cough, a door, or a voice too far off to transcribe: the agent stays
    quiet. Only words or the check-in after silence end the hold."""
    held, session, now, _ = line
    await held.start()
    for seconds in (1, 3, 9):
        speak(session, now, seconds, pause=1.0)
        await settle()
    assert held.active
    session.generate_reply.assert_not_called()
    # The silence clock starts when the last sound ended.
    now[0] += HOLD_SECONDS - 2
    held.check()
    session.generate_reply.assert_not_called()
    now[0] += 1
    held.check()
    session.generate_reply.assert_called_once_with(
        instructions=CHECK_IN, tool_choice="none"
    )
    await held.aclose()


async def test_music_split_into_short_bursts_keeps_the_hold(line):
    held, session, now, _ = line
    await held.start()
    # VAD cuts music into 3 s bursts with short gaps: together they are music.
    for _ in range(5):
        speak(session, now, 3, pause=0.2)
    await settle()
    assert held.active
    session.generate_reply.assert_not_called()
    await held.aclose()


def test_the_hold_check_asks_whether_the_words_wait_for_an_answer():
    """The hold check asks whether the words need the caller's answer, not
    whether a person said them: a speech bot that greets and asks is
    answered like a live rep, and a queue message asking nothing keeps the
    hold."""
    for line, verdict in (
        ("Thank you for holding, this is Sam. How can I help you?", "answer"),
        ("Okay, I found the order. It ships on Monday.", "answer"),
        ("For billing, say billing or press 1.", "answer"),
        ("Hi, I'm the virtual assistant. What can I help you with today?", "answer"),
        ("Your call is important to us. Please stay on the line.", "announcement"),
        ("You are next in line.", "announcement"),
        ("To get a callback instead, press 1, or stay on the line.", "announcement"),
    ):
        assert f'"{line}" -> {verdict}' in HOLD_SPEECH_PROMPT
    # Examples in more than one language: the check is not English only.
    assert "¿" in HOLD_SPEECH_PROMPT and "Merci" in HOLD_SPEECH_PROMPT
    # Only those words and an unsure verdict exist: no person-or-machine label.
    assert {str(x) for x in HoldSpeech} == {"answer", "announcement", "uncertain"}


async def test_the_hold_check_reads_the_saved_label(monkeypatch):
    seen = {}

    async def classify(_llm, prompt, *messages, labels):
        seen.update(prompt=prompt, messages=messages, labels=labels)
        return labels("answer")

    monkeypatch.setattr(hold_mod, "classify_speech", classify)
    llm = Mock()
    assert await hold_mod.try_classify_hold_speech(llm, "How may I help?") == (
        HoldSpeech.ANSWER
    )
    assert seen["prompt"] is HOLD_SPEECH_PROMPT
    assert seen["labels"] is HoldSpeech
    assert seen["messages"] == ("Latest speech:\nHow may I help?",)


class _LabelLLM(FakeLLM):
    """Saves ``label`` and keeps the tools it was offered."""

    def __init__(self, label: str):
        super().__init__()
        self.saved = label
        self.tools = []

    def chat(self, **kwargs):
        self.tools = kwargs["tools"]
        return _LabelStream(
            self,
            chat_ctx=kwargs["chat_ctx"],
            tools=kwargs["tools"],
            conn_options=DEFAULT_API_CONNECT_OPTIONS,
        )


class _LabelStream(LLMStream):
    async def _run(self):
        call = FunctionToolCall(
            call_id="label",
            name="save_prediction",
            arguments=json.dumps({"label": self._llm.saved}),
        )
        self._event_ch.send_nowait(
            ChatChunk(
                id="label", delta=ChoiceDelta(role="assistant", tool_calls=[call])
            )
        )


def _label_enum(tool) -> list[str]:
    """The labels the provider is offered, from LiveKit's strict schema (the
    one Anthropic and OpenAI get)."""
    schema = llm_utils.build_strict_openai_schema(tool)["function"]
    assert schema["strict"] is True
    params = schema["parameters"]
    assert params["additionalProperties"] is False
    label = params["properties"]["label"]
    return label.get("enum") or params["$defs"][label["$ref"].split("/")[-1]]["enum"]


async def test_the_shared_classifier_offers_and_reads_the_hold_labels():
    llm = _LabelLLM("announcement")
    verdict = await classify_speech(llm, "prompt", "words", labels=HoldSpeech)
    assert verdict is HoldSpeech.ANNOUNCEMENT
    (tool,) = llm.tools
    assert _label_enum(tool) == ["answer", "announcement", "uncertain"]
    # The pickup and menu checks keep their own labels, offered by value:
    # AMDCategory is a (str, Enum), whose str() is its class-qualified name.
    llm = _LabelLLM("machine-ivr")
    assert await classify_speech(llm, "prompt", "words") is AMDCategory.MACHINE_IVR
    (tool,) = llm.tools
    assert _label_enum(tool) == [c.value for c in AMDCategory]
    assert "machine-ivr" in _label_enum(tool)


def test_the_hold_note_answers_greetings_and_questions():
    """Words for the agent end the hold and get an answer, never a silent
    new hold. A menu gets its choice, not an introduction. Only words that
    are not for the agent go back to holding. A person coming back from a
    hold is not greeted again: only someone new hears who is calling."""
    assert "a greeting, a question, news about your call" in HOLD_ENDED_NOTE
    assert "without wait_for_other_party" in HOLD_ENDED_NOTE
    assert "A phone menu gets its choice" in HOLD_ENDED_NOTE
    assert "If a new person is on the line" in HOLD_ENDED_NOTE
    assert "only for words that are not for you" in HOLD_ENDED_NOTE
    assert "Never leave a queue you were asked to wait in" in HOLD_ENDED_NOTE


async def test_a_failed_hold_check_gives_no_verdict(monkeypatch):
    monkeypatch.setattr(
        hold_mod, "classify_speech", AsyncMock(side_effect=TimeoutError)
    )
    assert await hold_mod.try_classify_hold_speech(Mock(), "Hello?") is None
    assert await hold_mod.try_classify_hold_speech(None, "Hello?") is None


async def test_short_noise_and_words_keep_the_hold_quiet(line):
    held, session, now, _ = line
    await held.start()
    speak(session, now, 1)  # a click or a cough
    speak(session, now, 3, words="one second")
    await settle()
    session.generate_reply.assert_not_called()
    assert held.active
    await held.aclose()


async def test_a_hold_announcement_keeps_the_hold(line, monkeypatch):
    held, _, _, _ = line
    classify = AsyncMock(return_value=HoldSpeech.ANNOUNCEMENT)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    await held.start()
    assert await held.keep_holding("Your call is important to us.")
    assert held.active
    await held.aclose()


@pytest.mark.parametrize(
    "verdict", [HoldSpeech.ANSWER, HoldSpeech.UNCERTAIN, None, "error"]
)
async def test_other_words_end_the_hold(line, monkeypatch, verdict):
    held, _, _, _ = line
    classify = AsyncMock(return_value=None if verdict == "error" else verdict)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    await held.start()
    assert not await held.keep_holding("Okay, I found it.")
    assert not held.active
    await held.aclose()


async def test_no_classifier_means_words_end_the_hold():
    held = Hold(Session())
    await held.start()
    assert not await held.keep_holding("Hello?")
    assert not held.active
    await held.aclose()


async def test_no_prompt_while_the_agent_may_not_speak(line):
    """A handover contact is on the line: the hold ends without a prompt,
    so no old prompt is spoken once the contact leaves."""
    held, session, now, _ = line
    held._can_speak = lambda: False
    await held.start()
    now[0] = HOLD_SECONDS
    held.check()
    assert not held.active
    held._can_speak = lambda: True
    held.check()
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_hold_pauses_recovery_so_the_agent_never_hangs_up():
    session = Session()
    now = [0.0]
    held = Hold(session, clock=lambda: now[0])
    hangup = AsyncMock()
    recovery = ConversationRecovery(
        session,
        on_exhausted=hangup,
        can_recover=lambda: not held.active,
        clock=lambda: now[0],
    )
    await held.start()
    for second in range(0, int(HOLD_SECONDS), 10):
        now[0] = second
        await recovery.check()
    session.generate_reply.assert_not_called()
    hangup.assert_not_awaited()
    await held.aclose()
    await recovery.aclose()


async def test_agent_drops_a_held_announcement_and_notes_a_hold_end(monkeypatch):
    agent = SpeechSanitizingAgent(instructions="test")
    agent.keep_turn = Mock()
    held = Mock(active=True, auto=False)
    held.keep_holding = AsyncMock(return_value=True)
    agent.hold = held
    words = ChatMessage(role="user", content=["Please continue to hold."])
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(ChatContext(), words)
    agent.keep_turn.assert_called_once_with(words)

    seen = []

    def fake_llm_node(_agent, chat_ctx, _tools, _settings):
        seen.append([m.text_content for m in chat_ctx.messages()])

    monkeypatch.setattr(Agent.default, "llm_node", fake_llm_node)
    held.keep_holding = AsyncMock(return_value=False)
    turn_ctx = ChatContext()
    await agent.on_user_turn_completed(turn_ctx, words)
    # The note goes in LiveKit's copy for this turn's reply only.
    assert [m.text_content for m in turn_ctx.messages()] == [HOLD_ENDED_NOTE]
    assert not agent.chat_ctx.messages()
    # That reply is cancelled: a later prompt (a soft end, a check-in) is
    # made from the history, without the note.
    await agent.llm_node(ChatContext(), [], None)
    assert HOLD_ENDED_NOTE not in seen[-1]

    # A hold that music started: nobody asked to wait, so no hold note.
    held.active, held.auto = True, True
    turn_ctx = ChatContext()
    await agent.on_user_turn_completed(turn_ctx, words)
    await agent.llm_node(turn_ctx, [], None)
    assert HOLD_ENDED_NOTE not in seen[-1]


async def test_no_hold_starts_while_a_phone_menu_plays():
    held = Hold(Session())
    held.can_hold = lambda: False
    assert await held.start() is False
    assert not held.active
    held.can_hold = lambda: True
    assert await held.start() is True
    assert held.active
    await held.aclose()


async def test_the_wait_tool_tells_the_model_when_no_hold_started():
    ctx = ToolContext(
        call_id=None, organization_id=None, api=None, hangup=None, send_dtmf=None
    )
    ctx.hold = AsyncMock(return_value=False)
    result = await WAIT_SPEC.execute(ctx, {})
    assert result == "Not on hold: this is a phone menu. Keep going through it."
    ctx.hold = AsyncMock(return_value=True)
    assert await WAIT_SPEC.execute(ctx, {}) is None


async def test_a_menu_prompt_is_not_kept_by_a_hold():
    """A menu prompt goes to the menu handling, never to the hold check:
    the agent must be able to press a key."""
    agent = SpeechSanitizingAgent(instructions="test")
    agent.phone_menu = Mock(active=True)
    agent.phone_menu.observe = AsyncMock(return_value=AMDCategory.MACHINE_IVR)
    held = Mock(active=True, auto=False)
    held.keep_holding = AsyncMock(return_value=True)
    agent.hold = held
    words = ChatMessage(role="user", content=["For billing, press 2."])
    await agent.on_user_turn_completed(ChatContext(), words)
    held.keep_holding.assert_not_awaited()


async def test_an_early_reply_made_during_the_hold_check_is_dropped():
    """LiveKit can start a reply while the classifier runs. When the hold
    ends, that reply has no hold-ended note, so it is dropped again."""
    agent = SpeechSanitizingAgent(instructions="test")
    held = Mock(active=True, auto=False)
    drops = []
    agent._drop_early_reply = lambda: drops.append("dropped")

    async def check(_text):
        drops.append("checked")
        return False

    held.keep_holding = check
    agent.hold = held
    words = ChatMessage(role="user", content=["Thanks for waiting."])
    await agent.on_user_turn_completed(ChatContext(), words)
    assert drops == ["dropped", "checked", "dropped"]


async def test_hold_note_names_a_tool_every_call_has():
    assert WAIT_SPEC.name in HOLD_ENDED_NOTE


async def test_music_right_after_please_hold_is_music(line):
    held, session, now, _ = line
    speak(session, now, 2, words="One moment, please hold.", pause=0.5)
    await held.start()
    for _ in range(5):
        speak(session, now, 3, pause=0.2)
    await settle()
    assert held.active
    assert held._music
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_an_interim_guess_on_one_music_burst_does_not_hide_the_music(line):
    held, session, now, _ = line
    await held.start()
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="you", is_final=False)
    now[0] += 3
    session.emit("user_state_changed", new_state="listening")
    now[0] += 0.2
    for _ in range(4):
        speak(session, now, 3, pause=0.2)
    await settle()
    assert held._music
    assert held.active
    # A later wordless stretch in the same hold is music too.
    now[0] += 5
    speak(session, now, 4)
    await settle()
    assert held.active
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_a_stretch_is_judged_even_when_its_timer_runs_late(line):
    held, session, now, _ = line
    await held.start()
    speak(session, now, MUSIC_SECONDS + 2, pause=0.6)
    # The next burst starts after the gap, before the settle timer woke up.
    session.emit("user_state_changed", new_state="speaking")
    assert held._music
    now[0] += 4
    session.emit("user_state_changed", new_state="listening")
    await settle()
    assert held.active
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_short_spaced_noise_is_not_music(line):
    held, session, now, _ = line
    await held.start()
    # Clicks with pauses just under the gap: a long stretch, little audio.
    for _ in range(25):
        speak(session, now, 0.05, pause=0.45)
    await settle()
    assert not held._music
    assert held.active
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_choppy_music_with_pauses_is_music(line):
    held, session, now, _ = line
    await held.start()
    # 9 s of audio over a 14 s stretch: most of it is sound, so it is music.
    for _ in range(6):
        speak(session, now, 1.5, pause=0.45)
    now[0] += 3.0
    await settle()
    assert held._music
    assert held.active
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_one_stray_word_in_one_long_music_burst_keeps_the_music(line):
    held, session, now, _ = line
    await held.start()
    session.emit("user_state_changed", new_state="speaking")
    now[0] += 1
    session.emit("user_input_transcribed", transcript="you", is_final=False)
    now[0] += 39
    session.emit("user_state_changed", new_state="listening")
    await settle()
    assert held._music
    assert held.active
    await held.aclose()


async def test_late_finals_of_talk_do_not_make_it_music(line):
    held, session, now, _ = line
    await held.start()
    # Talk in short phrases; each final lands just after the next one starts.
    for i in range(7):
        session.emit("user_state_changed", new_state="speaking")
        if i:
            now[0] += 0.3
            session.emit("user_input_transcribed", transcript="okay", is_final=True)
            now[0] += 1.7
        else:
            now[0] += 2
        session.emit("user_state_changed", new_state="listening")
        now[0] += 0.3
    session.emit("user_input_transcribed", transcript="sure", is_final=True)
    await settle()
    assert not held._music
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_the_rest_of_please_hold_is_not_a_quiet_voice(line):
    held, session, now, _ = line
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="please hold", is_final=True)
    now[0] += 1
    await held.start()  # they keep talking to a colleague, no new transcript
    now[0] += 3
    session.emit("user_state_changed", new_state="listening")
    await settle()
    session.generate_reply.assert_not_called()
    assert held.active
    await held.aclose()


async def test_music_with_long_soft_pauses_is_still_music(line):
    held, session, now, _ = line
    await held.start()
    # Short bursts with pauses just under the gap: 12 s of wordless audio.
    for _ in range(8):
        speak(session, now, 1.5, pause=0.4)
    await settle()
    assert held._music
    assert held.active
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_music_that_starts_without_a_gap_after_please_hold(line):
    held, session, now, _ = line
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="please hold", is_final=True)
    now[0] += 1
    await held.start()
    now[0] += 30  # the same VAD burst runs on into the music
    session.emit("user_state_changed", new_state="listening")
    await settle()
    assert held._music
    assert held.active
    await held.aclose()


async def test_speech_with_only_interims_is_not_a_quiet_voice(line):
    held, session, now, _ = line
    await held.start()
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="okay I", is_final=False)
    now[0] += 3
    session.emit("user_state_changed", new_state="listening")
    await settle()  # the final transcript has not come yet
    session.generate_reply.assert_not_called()
    assert held.active
    await held.aclose()


async def test_talk_that_goes_on_after_please_hold_is_not_a_quiet_voice(line):
    held, session, now, _ = line
    session.emit("user_state_changed", new_state="speaking")
    session.emit("user_input_transcribed", transcript="please hold", is_final=True)
    now[0] += 1
    await held.start()  # they keep talking to a colleague
    now[0] += 1
    session.emit("user_input_transcribed", transcript="can you", is_final=False)
    now[0] += 2
    session.emit("user_state_changed", new_state="listening")
    await settle()
    session.generate_reply.assert_not_called()
    assert held.active
    await held.aclose()


async def test_long_speech_is_not_music(line):
    held, session, now, _ = line
    await held.start()
    # Speech-to-text streams interim words all through real speech.
    session.emit("user_state_changed", new_state="speaking")
    for _ in range(12):
        session.emit("user_input_transcribed", transcript="the ref", is_final=False)
        now[0] += 1
    session.emit("user_state_changed", new_state="listening")
    await settle()
    assert not held._music
    await held.aclose()


async def test_a_late_transcript_takes_back_a_long_burst(line):
    held, session, now, _ = line
    await held.start()
    session.emit("user_state_changed", new_state="speaking")
    now[0] += MUSIC_SECONDS + 2
    session.emit("user_state_changed", new_state="listening")
    now[0] += 0.4
    session.emit("user_input_transcribed", transcript="the reference is", is_final=True)
    await settle()
    assert not held._music
    session.generate_reply.assert_not_called()
    await held.aclose()


def test_hold_note_overrides_the_background_voices_rule():
    """The shared prompt asks about background voices. During a hold they are
    expected, so the note tells the agent not to ask about them."""
    assert "other voices in the background" in prompts.build_voice_instructions(
        None, None
    )
    assert "background voices" in HOLD_ENDED_NOTE
    assert "do not mention them" in HOLD_ENDED_NOTE


async def test_a_check_in_waits_until_the_agent_may_speak(line):
    """A prompt the agent cannot speak yet keeps the hold, and goes out on a
    later check: the hold never ends silently."""
    held, session, now, _ = line
    await held.start()
    session.agent_state = "speaking"
    now[0] = HOLD_SECONDS
    held.check()
    session.generate_reply.assert_not_called()
    assert held.active
    session.agent_state = "listening"
    held.check()
    session.generate_reply.assert_called_once_with(
        instructions=CHECK_IN, tool_choice="none"
    )
    assert held.active  # a hold they asked for goes on after a check-in
    await held.aclose()


async def test_close_waits_for_a_running_hold_check(line, monkeypatch):
    """The classifier is closed after the hold: never under a running check."""
    held, _, _, _ = line
    release = asyncio.Event()

    async def slow(_llm, _text):
        await release.wait()
        return HoldSpeech.ANSWER

    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", slow)
    await held.start()
    check = asyncio.create_task(held.keep_holding("One moment."))
    await asyncio.sleep(0)
    closing = asyncio.create_task(held.aclose())
    await asyncio.sleep(0.01)
    assert not closing.done()
    release.set()
    await asyncio.gather(check, closing)


def test_hold_classifier_uses_amds_and_else_builds_its_own_once():
    amd_llm, own_llm = Mock(), Mock()
    build = Mock(return_value=(own_llm, [own_llm]))
    with_amd = HoldClassifier(lambda: amd_llm, build)
    assert with_amd() is amd_llm
    build.assert_not_called()

    without = HoldClassifier(lambda: None, build)
    assert without() is own_llm
    assert without() is own_llm
    build.assert_called_once()
    assert without.owned == [own_llm]


def test_hold_classifier_build_failure_means_no_classifier():
    failing = HoldClassifier(lambda: None, Mock(side_effect=RuntimeError("no key")))
    assert failing() is None
    assert failing.owned == []


def test_a_failed_hold_classifier_build_is_tried_once_more():
    own_llm = Mock()
    build = Mock(side_effect=[RuntimeError("timeout"), (own_llm, [own_llm])])
    classifier = HoldClassifier(lambda: None, build)
    assert classifier() is None
    assert classifier() is own_llm
    assert classifier() is own_llm
    assert build.call_count == 2

    failing = Mock(side_effect=RuntimeError("no key"))
    broken = HoldClassifier(lambda: None, failing)
    for _ in range(4):
        assert broken() is None
    assert failing.call_count == 2


async def test_a_put_off_prompt_is_dropped_when_they_start_talking(line):
    held, session, now, _ = line
    await held.start()
    session.agent_state = "speaking"
    now[0] = HOLD_SECONDS
    held.check()
    session.agent_state = "listening"
    session.emit("user_state_changed", new_state="speaking")
    held.check()
    session.emit("user_input_transcribed", transcript="I found it", is_final=False)
    held.check()
    session.generate_reply.assert_not_called()
    assert held.active  # their turn ends the hold
    await held.aclose()


async def test_a_put_off_music_hold_check_in_expires(line):
    """A music hold's check-in ends it; put off too long, the hold ends
    without it and normal recovery takes over."""
    held, session, now, _ = line
    allow_music_holds(held, session)
    held.start_for_music()
    session.agent_state = "speaking"
    now[0] = AUTO_HOLD_SECONDS
    held.check()
    now[0] += hold_mod.PENDING_SECONDS + 1
    session.agent_state = "listening"
    held.check()
    session.generate_reply.assert_not_called()
    assert not held.active  # normal recovery takes over
    await held.aclose()


async def test_the_hold_classifier_is_made_ready_when_the_hold_starts():
    made = Mock(return_value=None)
    held = Hold(Session(), classifier=made)
    await held.start()
    made.assert_called_once()
    await held.aclose()


def test_the_calls_own_model_is_never_the_hold_classifier():
    conversation, checker = Mock(), Mock()
    assert own_classifier((conversation, []), conversation) == (None, [])
    assert own_classifier((checker, [checker]), conversation) == (checker, [checker])


@pytest.mark.parametrize("org_fallback", [None, False])
def test_a_call_with_the_customers_own_model_checks_holds_with_house_checkers(
    monkeypatch, org_fallback
):
    """AMD uses the customer's model on these calls; the hold check uses the
    house checkers instead, so a word in hold music does not end the hold."""

    house = Mock(spec=amd.LLM)
    monkeypatch.setattr(
        amd,
        "house_llm",
        lambda provider, model: house if provider == "anthropic" else None,
    )
    session = Mock()
    if org_fallback is None:
        llm, owned = agent_mod.build_hold_classifier(session, llm_override=True)
    else:
        org = Mock(fallback_enabled=org_fallback)
        llm, owned = agent_mod.build_hold_classifier(session, org_cfgs={"llm": org})
    assert llm is not None and llm is not session.llm
    assert owned == [house]


def test_no_house_checker_means_no_hold_classifier(monkeypatch):

    monkeypatch.setattr(amd, "house_llm", lambda provider, model: None)
    session = Mock()
    assert agent_mod.build_hold_classifier(session, llm_override=True) == (None, [])


def burst(session, now, seconds, *, words="", words_at=0.0, pause=1.0, held=None):
    """One VAD burst with ``words`` heard ``words_at`` seconds into it.
    Runs the hold's once-a-second check while it plays, when given."""
    session.emit("user_state_changed", new_state="speaking")
    end = now[0] + seconds
    if words:
        now[0] += words_at
        session.emit("user_input_transcribed", transcript=words, is_final=True)
    while held is not None and now[0] + 1 < end:
        now[0] += 1
        held.check()
    now[0] = end
    session.emit("user_state_changed", new_state="listening")
    now[0] += pause


async def test_ten_minutes_of_music_with_stray_words_then_a_person(line, monkeypatch):
    """Asked to hold: choppy music with words speech-to-text heard in it gets
    no prompt and no reply; the person who comes back is answered."""
    held, session, now, _ = line
    classify = AsyncMock(return_value=HoldSpeech.ANSWER)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    await held.start()
    while now[0] < 600:
        burst(session, now, 50, words="Okay.", words_at=5, pause=0.2, held=held)
        await settle()
        # The turn of that stray word: kept unanswered.
        assert await held.keep_holding("Okay.")
        held.check()
    classify.assert_not_awaited()
    session.generate_reply.assert_not_called()
    assert held.active
    # Music, then a person with no pause in the audio.
    burst(
        session,
        now,
        33,
        words="Hi, thanks for waiting, I have an update.",
        words_at=30,
        pause=0.2,
        held=held,
    )
    # The final is in hand: a flush with nothing left must not hold the
    # reply for LiveKit's default 2 s.
    session.commit_user_turn.assert_called_once_with(
        transcript_timeout=hold_mod.COMMIT_TRANSCRIPT_WAIT_SECONDS
    )
    assert hold_mod.COMMIT_TRANSCRIPT_WAIT_SECONDS <= 0.5
    assert not await held.keep_holding(
        "Okay. Hi, thanks for waiting, I have an update."
    )
    classify.assert_awaited_once()
    session.generate_reply.assert_not_called()  # the turn itself is the reply
    await held.aclose()


async def test_words_at_the_end_of_music_are_not_drowned(line):
    held, session, now, _ = line
    await held.start()
    burst(session, now, 14, words="Hello?", words_at=13, pause=0.2)
    assert not held.drowned_words()
    await held.aclose()


async def test_a_short_word_after_music_does_not_end_the_turn(line):
    held, session, now, _ = line
    await held.start()
    burst(session, now, 20, pause=0.2)
    await settle()
    burst(session, now, 14, words="Okay.", words_at=12, pause=0.2)
    session.commit_user_turn.assert_not_called()
    await held.aclose()


async def test_music_outside_a_hold_starts_one_when_allowed(line):
    held, session, now, _ = line
    burst(session, now, MUSIC_SECONDS + 1)
    await settle()
    assert not held.active  # music holds are off until the call allows them
    allow_music_holds(held, session)
    burst(session, now, MUSIC_SECONDS + 1)
    await settle()
    assert held.active and held.auto
    session.generate_reply.assert_not_called()
    await held.aclose()


async def test_talk_outside_a_hold_starts_no_hold(line):
    held, session, now, _ = line
    allow_music_holds(held, session)
    for _ in range(4):
        burst(session, now, 4, words="and then I said", words_at=1, pause=0.3)
    await settle()
    assert not held.active
    await held.aclose()


async def test_a_music_hold_checks_in_after_two_minutes_and_music_restarts_it(line):
    """Wordless audio (wind, a far-off voice) keeps the agent quiet for two
    minutes at most: then it checks in and the silence prompts run again.
    Music that goes on starts a new hold."""
    held, session, now, _ = line
    allow_music_holds(held, session)
    held.start_for_music()
    # Music plays on (a burst in progress keeps the silence clock at zero).
    session.emit("user_state_changed", new_state="speaking")
    now[0] = HOLD_SECONDS - 1
    held.check()
    session.generate_reply.assert_not_called()
    now[0] = HOLD_SECONDS
    held.check()
    session.generate_reply.assert_called_once_with(
        instructions=AUTO_CHECK_IN, tool_choice="none"
    )
    assert not held.active
    session.emit("user_state_changed", new_state="listening")
    burst(session, now, MUSIC_SECONDS + 1)
    await settle()
    assert held.active and held.auto
    await held.aclose()


async def test_agent_answers_words_outside_music(monkeypatch):
    agent = SpeechSanitizingAgent(instructions="test")
    session = Session()
    now = [0.0]
    held = Hold(session, clock=lambda: now[0])
    allow_music_holds(held, session)
    agent.hold = held
    burst(session, now, 3, words="Can you hear me?", words_at=1, pause=0.2)
    turn_ctx = ChatContext()
    await agent.on_user_turn_completed(
        turn_ctx, ChatMessage(role="user", content=["Can you hear me?"])
    )
    assert not held.active
    await held.aclose()


async def test_a_long_turn_with_noise_after_it_is_answered(monkeypatch):
    """Steady noise behind a person: their sentence is not music."""
    agent = SpeechSanitizingAgent(instructions="test")
    session = Session()
    now = [0.0]
    held = Hold(session, clock=lambda: now[0])
    allow_music_holds(held, session)
    agent.hold = held
    text = "Hi, I need to move my booking to Friday."
    burst(session, now, 15, words=text, words_at=2, pause=0.2)
    await agent.on_user_turn_completed(
        ChatContext(), ChatMessage(role="user", content=[text])
    )
    assert not held.active
    await held.aclose()


async def test_a_short_hello_after_music_goes_to_the_classifier(line, monkeypatch):
    """Someone back from a hold with only "Hello?" is answered."""
    held, session, now, _ = line
    classify = AsyncMock(return_value=HoldSpeech.ANSWER)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    await held.start()
    burst(session, now, MUSIC_SECONDS + 1, pause=0.2)
    await settle()
    burst(session, now, 2, words="Hello?", words_at=1, pause=0.2)
    assert not await held.keep_holding("Hello?")
    classify.assert_awaited_once()
    await held.aclose()


async def test_a_music_hold_asks_the_classifier_about_a_word_in_the_music(
    line, monkeypatch
):
    """Nobody asked to wait: a word heard inside the music goes to the
    classifier, which keeps the hold only for a recording. A short word after
    the music, or a sentence over it, ends the hold at once, with no wait
    for a check."""
    held, session, now, _ = line
    classify = AsyncMock(return_value=HoldSpeech.ANNOUNCEMENT)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    allow_music_holds(held, session)
    held.start_for_music()
    burst(session, now, 20, words="Okay.", words_at=1, pause=0.2)
    assert held.drowned_words()
    assert await held.keep_holding("Okay.")
    assert held.active
    classify.assert_awaited_once()
    classify.reset_mock()
    await settle()
    burst(session, now, 2, words="Hello?", words_at=1, pause=0.2)
    assert not await held.keep_holding("Hello?")
    assert not held.active
    held.start_for_music()
    text = "Hi, thanks for waiting, I have an update."
    burst(session, now, 20, words=text, words_at=1, pause=0.2)
    assert not await held.keep_holding(text)
    assert not held.active
    classify.assert_not_awaited()
    await held.aclose()


async def test_a_yes_over_car_noise_in_a_music_hold_is_answered(line, monkeypatch):
    held, session, now, _ = line
    classify = AsyncMock(return_value=HoldSpeech.ANSWER)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    allow_music_holds(held, session)
    held.start_for_music()
    burst(session, now, 20, words="Yes.", words_at=1, pause=0.2)
    assert not await held.keep_holding("Yes.")
    assert not held.active
    classify.assert_awaited_once()
    await held.aclose()


async def test_music_starts_no_hold_before_or_during_the_agents_first_turn(line):
    held, session, now, _ = line
    held.can_auto_hold = lambda: True
    # An inbound call before the greeting: noise starts no hold.
    burst(session, now, MUSIC_SECONDS + 1, held=held)
    await settle()
    assert not held.active
    # The greeting plays over the noise: still no hold.
    session.agent_state = "speaking"
    session.emit("agent_state_changed", old_state="listening", new_state="speaking")
    burst(session, now, MUSIC_SECONDS + 1, held=held)
    await settle()
    assert not held.active
    # The greeting is done: music starts a hold.
    session.agent_state = "listening"
    session.emit("agent_state_changed", old_state="speaking", new_state="listening")
    burst(session, now, MUSIC_SECONDS + 1, held=held)
    await settle()
    assert held.active and held.auto
    await held.aclose()


async def test_music_that_starts_while_the_agent_talks_starts_a_hold(line):
    """One unbroken burst that began during the agent's turn is watched once
    the agent stops talking."""
    held, session, now, _ = line
    allow_music_holds(held, session)
    session.agent_state = "speaking"
    session.emit("agent_state_changed", old_state="listening", new_state="speaking")
    session.emit("user_state_changed", new_state="speaking")
    session.agent_state = "listening"
    session.emit("agent_state_changed", old_state="speaking", new_state="listening")
    now[0] += MUSIC_SECONDS + 1
    await asyncio.sleep(1.2)  # the watcher's once-a-second check
    assert held.active and held.auto
    await held.aclose()


async def test_long_words_before_noise_in_an_asked_hold_go_to_the_classifier(
    line, monkeypatch
):
    """A person speaking over a noisy floor: their words are followed by
    wordless noise, but more than a word or two is checked, not kept."""
    classify = AsyncMock(return_value=HoldSpeech.ANSWER)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    held, session, now, _ = line
    await held.start()
    words = "I found the order, it ships on Monday."
    burst(session, now, MUSIC_SECONDS + 4, words=words, words_at=1, pause=0.2)
    assert held.drowned_words()
    assert not await held.keep_holding(words)
    classify.assert_awaited_once()
    await held.aclose()


async def test_a_late_final_after_music_does_not_make_the_words_music(monkeypatch):
    """Asked to hold: the person speaks after the music ended, and the final
    transcript comes late. The music before their words is not after them,
    so they are answered."""
    classify = AsyncMock(return_value=HoldSpeech.ANSWER)
    monkeypatch.setattr(hold_mod, "try_classify_hold_speech", classify)
    session = Session()
    now = [0.0]
    held = Hold(session, classifier=lambda: Mock(), clock=lambda: now[0])
    await held.start()
    burst(session, now, 12, pause=1.5)  # music until 12, quiet until 13.5
    burst(session, now, 3, pause=3.0)  # the person until 16.5, no interim
    text = "Hi, I found your booking."
    # The final transcript, 3 s after the audio ended.
    session.emit("user_input_transcribed", transcript=text, is_final=True)
    assert not held.drowned_words()
    assert not await held.keep_holding(text)
    classify.assert_awaited_once()
    await held.aclose()


async def test_a_short_answer_with_noise_after_it_is_answered():
    agent = SpeechSanitizingAgent(instructions="test")
    session = Session()
    now = [0.0]
    held = Hold(session, clock=lambda: now[0])
    allow_music_holds(held, session)
    agent.hold = held
    burst(session, now, 20, words="Yes.", words_at=1, pause=0.2)
    await agent.on_user_turn_completed(
        ChatContext(), ChatMessage(role="user", content=["Yes."])
    )
    assert not held.active
    await held.aclose()


async def test_a_short_answer_before_noise_starts_a_music_hold_is_answered():
    """The noise after "Yes." runs on long enough to start a music hold while
    it plays: the answer said before that hold began still gets a reply."""
    agent = SpeechSanitizingAgent(instructions="test")
    session = Session()
    now = [0.0]
    held = Hold(session, clock=lambda: now[0])
    allow_music_holds(held, session)
    agent.hold = held
    burst(session, now, 30, words="Yes.", words_at=1, pause=0.2, held=held)
    assert held.auto  # the noise started a music hold while it played
    await agent.on_user_turn_completed(
        ChatContext(), ChatMessage(role="user", content=["Yes."])
    )
    assert not held.active
    await held.aclose()


async def test_a_failed_turn_end_is_logged(line, caplog):
    held, session, now, _ = line
    failed = asyncio.get_running_loop().create_future()
    session.commit_user_turn = Mock(return_value=failed)
    await held.start()
    burst(session, now, MUSIC_SECONDS + 1, pause=0.2)
    await settle()
    burst(session, now, 15, words="Hi, thanks for waiting.", words_at=12)
    session.commit_user_turn.assert_called_once()
    failed.set_exception(RuntimeError("closed"))
    await asyncio.sleep(0)
    assert "could not end the turn" in caplog.text
    await held.aclose()


async def test_unbroken_music_starts_a_music_hold_while_it_plays(line):
    """Music with no pause never ends a stretch: it is judged while it plays."""
    held, session, now, _ = line
    allow_music_holds(held, session)
    session.emit("user_state_changed", new_state="speaking")
    now[0] += MUSIC_SECONDS - 1
    held.check()
    assert not held.active
    now[0] += 1
    held.check()
    assert held.active and held.auto and held._music
    await held.aclose()


async def test_a_person_after_unbroken_music_ends_the_turn(line):
    """Asked to hold; music plays as one burst; a person talks over its end."""
    held, session, now, _ = line
    await held.start()
    session.emit("user_state_changed", new_state="speaking")
    now[0] += 60
    session.emit(
        "user_input_transcribed",
        transcript="Hi, thanks for holding, I have it here.",
        is_final=True,
    )
    session.commit_user_turn.assert_called_once()
    await held.aclose()


async def test_recovery_never_ends_a_silent_hold_they_asked_for():
    session = Session()
    now = [0.0]
    held = Hold(session, clock=lambda: now[0])
    hangup = AsyncMock()
    recovery = ConversationRecovery(
        session,
        on_exhausted=hangup,
        can_recover=lambda: not held.active,
        clock=lambda: now[0],
    )
    await held.start()
    for second in range(0, int(HOLD_SECONDS * 5), 5):
        now[0] = second
        held.check()
        await recovery.check()
    hangup.assert_not_awaited()
    assert held.active
    calls = session.generate_reply.call_args_list
    assert len(calls) == 4  # one check-in per two minutes, nothing else
    assert all(c.kwargs["instructions"] == CHECK_IN for c in calls)
    await held.aclose()
    await recovery.aclose()


async def test_a_put_off_check_in_is_dropped_and_the_hold_goes_on(line):
    held, session, now, _ = line
    await held.start()
    session.agent_state = "speaking"
    now[0] = HOLD_SECONDS
    held.check()
    now[0] += hold_mod.PENDING_SECONDS + 1
    session.agent_state = "listening"
    held.check()
    session.generate_reply.assert_not_called()
    assert held.active
    now[0] += HOLD_SECONDS
    held.check()
    session.generate_reply.assert_called_once()
    await held.aclose()
