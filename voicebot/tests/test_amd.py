"""Answering machine detection: construction, verdict handling, observability.

The per-category tests drive the real ``entrypoint`` with ``run_amd``
monkeypatched, so they assert the wiring (hang up vs. speak, what lands in
``captured``, what reaches ``call_events``) rather than LiveKit's classifier.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.config import settings as core_settings
from hailhq.core.models import Call, CallEvent
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import amd as amd_mod
from hailhq.voicebot import ivr as ivr_mod
from hailhq.voicebot import recording
from hailhq.voicebot import voicemail as voicemail_mod
from hailhq.voicebot.agent import AI_DISCLOSURE_LINE
from hailhq.voicebot.amd import (
    MACHINE_HANGUP_CATEGORIES,
    NO_SPEECH_THRESHOLD_SECONDS,
    amd_end_reason,
    ivr_navigation_instructions,
    run_amd,
)
from hailhq.voicebot.classify import classify_speech
from hailhq.voicebot.spoken_lines import spoken_lines
from livekit import rtc
from livekit.agents import StopResponse
from livekit.agents.llm import (
    ChatChunk,
    ChatContext,
    ChatMessage,
    ChoiceDelta,
    FunctionToolCall,
    LLMStream,
)
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS
from livekit.agents.voice.amd import AMDCategory, AMDPredictionEvent
from livekit.agents.voice.amd.classifier import _AMDClassifier
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import Self

from ._fakes import FakeLLM
from .test_agent import _make_call_row

# --------------------------------------------------------------------------- #
# run_amd construction
# --------------------------------------------------------------------------- #


class _RecordingAMD:
    """Stand-in for livekit.agents.voice.amd.AMD recording its kwargs."""

    last_kwargs: ClassVar[dict[str, Any]] = {}
    result: AMDPredictionEvent | None = None

    def __init__(self, session: Any, **kwargs: Any) -> None:
        type(self).last_kwargs = {"session": session, **kwargs}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self) -> AMDPredictionEvent:
        assert type(self).result is not None
        return type(self).result


def _prediction(category: str) -> AMDPredictionEvent:
    return AMDPredictionEvent(
        speech_duration=1.0,
        category=AMDCategory(category),
        reason="test",
        transcript="hello you have reached",
        delay=0.1,
    )


def _session_with_layers() -> SimpleNamespace:
    return SimpleNamespace(llm=FakeLLM(), stt=object())


async def test_run_amd_passes_session_layers_and_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AMD must classify on the session's own brain, not LiveKit Inference."""
    _RecordingAMD.result = _prediction("human")
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)

    session = _session_with_layers()
    call_id = UUID("11111111-2222-3333-4444-5555555555aa")

    result = await run_amd(session, call_id)  # type: ignore[arg-type]

    assert result is not None and result.category == AMDCategory.HUMAN
    kwargs = _RecordingAMD.last_kwargs
    assert kwargs["session"] is session
    assert kwargs["llm"] is session.llm
    assert kwargs["stt"] is session.stt
    assert kwargs["participant_identity"] == f"caller-{call_id}"
    assert kwargs["detection_options"] == {
        "timeout": amd_mod.POST_ANSWER_TIMEOUT_SECONDS,
        "no_speech_threshold": NO_SPEECH_THRESHOLD_SECONDS,
        "human_speech_threshold": amd_mod.SHORT_PICKUP_SPEECH_SECONDS,
        "human_silence_threshold": amd_mod.SHORT_PICKUP_SILENCE_SECONDS,
        "prompt": amd_mod.GREETING_CLASSIFICATION_PROMPT,
    }
    assert kwargs["wait_until_finished"] is False
    assert not kwargs.get("suppress_compatibility_warning", False)
    # ivr_detection is left at LiveKit's default (True) on purpose.
    assert "ivr_detection" not in kwargs


async def test_run_amd_returns_none_when_detection_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A detection failure must never kill the call."""

    class _Boom:
        def __init__(self, *_a: object, **_k: object) -> None:
            raise RuntimeError("classifier exploded")

    monkeypatch.setattr(amd_mod, "AMD", _Boom)

    assert await run_amd(_session_with_layers(), UUID(int=1)) is None  # type: ignore[arg-type]


async def test_audio_ready_is_published_after_amd_is_armed(monkeypatch):
    order = []

    class Detector(_RecordingAMD):
        async def __aenter__(self):
            order.append("armed")
            return self

        async def execute(self):
            order.append("classify")
            return _prediction("human")

    async def ready():
        order.append("ready")

    monkeypatch.setattr(amd_mod, "AMD", Detector)
    await run_amd(_session_with_layers(), UUID(int=1), on_ready=ready)
    assert order == ["armed", "ready", "classify"]


async def test_post_answer_deadline_releases_continuous_speech(monkeypatch):
    """The real classifier must release speech even without end-of-turn."""

    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    monkeypatch.setattr(amd_mod, "POST_ANSWER_TIMEOUT_SECONDS", 0.03)
    _RecordingAMD.result = _prediction("human")
    await run_amd(_session_with_layers(), UUID(int=1))
    kwargs = _RecordingAMD.last_kwargs
    classifier = _AMDClassifier(
        llm=FakeLLM(),
        wait_until_finished=kwargs["wait_until_finished"],
        **kwargs["detection_options"],
    )
    try:
        # Constructing/arming AMD before the dial must not consume its budget.
        await asyncio.sleep(0.04)
        assert not classifier._verdict_ready.is_set()
        classifier.start_detection_timer()
        classifier.start_listening()
        classifier.on_user_speech_started()
        await asyncio.wait_for(classifier._verdict_ready.wait(), timeout=0.2)
        assert classifier._verdict_result.category == AMDCategory.UNCERTAIN
        assert classifier._verdict_result.reason == "detection_timeout"
    finally:
        await classifier.close()


class _GreetingLLM(FakeLLM):
    def __init__(self, category: str):
        super().__init__()
        self.category = category
        self.transcripts: list[str] = []

    def chat(self, **kwargs):
        self.transcripts.append(kwargs["chat_ctx"].items[-1].text_content)
        return _GreetingStream(
            self,
            chat_ctx=kwargs["chat_ctx"],
            tools=kwargs["tools"],
            conn_options=DEFAULT_API_CONNECT_OPTIONS,
        )


class _GreetingStream(LLMStream):
    async def _run(self):
        self._event_ch.send_nowait(
            ChatChunk(
                id="greeting",
                delta=ChoiceDelta(
                    role="assistant",
                    tool_calls=[
                        FunctionToolCall(
                            call_id="greeting",
                            name="save_prediction",
                            arguments=json.dumps({"label": self._llm.category}),
                        )
                    ],
                ),
            )
        )


async def _timed_classifier(monkeypatch, llm):
    """Use production detection options with time scaled 10x for SDK tests."""

    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    _RecordingAMD.result = _prediction("human")
    await run_amd(_session_with_layers(), UUID(int=1))
    kwargs = _RecordingAMD.last_kwargs
    options = dict(kwargs["detection_options"])
    for timed in (
        "timeout",
        "no_speech_threshold",
        "human_speech_threshold",
        "human_silence_threshold",
    ):
        options[timed] *= 0.1
    classifier = _AMDClassifier(
        llm=llm,
        wait_until_finished=kwargs["wait_until_finished"],
        max_endpointing_delay=0.05,
        machine_silence_threshold=0.04,
        **options,
    )
    classifier.start_detection_timer()
    classifier.start_listening()
    return classifier


@pytest.mark.parametrize(
    "category,transcript",
    [
        (
            "machine-vm",
            (
                "Cannot take your call right now. Leave a message after the tone. "
                "When finished, press the pound key or hang up."
            ),
        ),
        ("machine-ivr", "Welcome to our office. For reception, press one."),
    ],
)
async def test_long_greeting_waits_for_transcript_and_machine_verdict(
    monkeypatch, category, transcript
):
    """A nine-second greeting must reach the classifier before fallback wins."""
    llm = _GreetingLLM(category)
    classifier = await _timed_classifier(monkeypatch, llm)
    try:
        classifier.on_user_speech_started()
        await asyncio.sleep(0.9)
        assert not classifier._verdict_ready.is_set()
        classifier.on_user_speech_ended(silence_duration=0)
        classifier.push_text(transcript)
        classifier.on_end_of_turn()
        await asyncio.wait_for(classifier._verdict_ready.wait(), timeout=0.5)
        assert classifier._verdict_result.category == AMDCategory(category)
        assert classifier._verdict_result.reason == "llm"
        assert classifier._verdict_result.transcript == transcript
        assert llm.transcripts == [transcript]
    finally:
        await classifier.close()


async def test_short_human_greeting_does_not_wait_for_detection_deadline(monkeypatch):
    classifier = await _timed_classifier(monkeypatch, _GreetingLLM("human"))
    try:
        classifier.on_user_speech_started()
        await asyncio.sleep(0.01)
        classifier.on_user_speech_ended(silence_duration=0)
        classifier.push_text("Hello?")
        await asyncio.wait_for(classifier._verdict_ready.wait(), timeout=0.3)
        assert classifier._verdict_result.category == AMDCategory.HUMAN
        assert classifier._verdict_result.reason == "llm"
    finally:
        await classifier.close()


async def test_silent_pickup_keeps_three_second_limit(monkeypatch):
    llm = _GreetingLLM("human")
    classifier = await _timed_classifier(monkeypatch, llm)
    try:
        await asyncio.wait_for(classifier._verdict_ready.wait(), timeout=0.6)
        assert classifier._verdict_result.category == AMDCategory.UNCERTAIN
        assert classifier._verdict_result.reason == "no_speech_timeout"
        assert llm.transcripts == []
    finally:
        await classifier.close()


async def test_continuous_speech_remains_bounded_with_production_options(monkeypatch):
    llm = _GreetingLLM("human")
    classifier = await _timed_classifier(monkeypatch, llm)
    try:
        classifier.on_user_speech_started()
        await asyncio.wait_for(classifier._verdict_ready.wait(), timeout=2.5)
        assert classifier._verdict_result.category == AMDCategory.UNCERTAIN
        assert classifier._verdict_result.reason == "detection_timeout"
        assert llm.transcripts == []
    finally:
        await classifier.close()


def test_prompt_calls_a_short_live_greeting_a_person() -> None:
    flat = " ".join(amd_mod.GREETING_CLASSIFICATION_PROMPT.split())
    for greeting in ("'Hi'", "'Hello?'", "'Yes?'", "'Hej?'", "'Allô ?'"):
        assert greeting in flat
    assert "A short live greeting that ends and waits for a reply" in flat
    assert "do not guess human just because the greeting is short" not in flat
    # A greeting that continues still waits for the voicemail cues.
    assert "wait for the voicemail cues" in flat
    for kept in (
        "an invitation to leave a message",
        "a tone",
        "you've reached",
        "not available",
        "machine-vm:",
        "machine-ivr:",
        "machine-unavailable:",
        "laissez un message après le bip",
        "clearly mid-sentence, use postpone_termination",
    ):
        assert kept in flat


async def test_dial_gate_is_released_when_amd_is_skipped() -> None:
    """A session without a plain LLM skips AMD but must still let the API dial."""
    released = []

    async def ready():
        released.append(True)

    session = SimpleNamespace(llm=object(), stt=object())
    assert await run_amd(session, UUID(int=1), on_ready=ready) is None  # type: ignore[arg-type]
    assert released == [True]


async def test_dial_gate_is_released_once_when_amd_fails_to_arm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released = []

    class Broken(_RecordingAMD):
        async def __aenter__(self):
            raise ValueError("classifier could not be resolved")

    async def ready():
        released.append(True)

    monkeypatch.setattr(amd_mod, "AMD", Broken)
    assert await run_amd(_session_with_layers(), UUID(int=1), on_ready=ready) is None  # type: ignore[arg-type]
    assert released == [True]


async def test_run_amd_gives_up_when_detection_never_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AMD's own budget arms only once the SIP track publishes; a leg that
    never publishes would otherwise block entrypoint forever."""

    class _NeverSettles(_RecordingAMD):
        async def execute(self) -> AMDPredictionEvent:
            await asyncio.Event().wait()  # pragma: no cover — never returns
            raise AssertionError("unreachable")

    monkeypatch.setattr(amd_mod, "AMD", _NeverSettles)
    monkeypatch.setattr(amd_mod, "DETECTION_TIMEOUT_SECONDS", 0.01)

    assert await run_amd(_session_with_layers(), UUID(int=4)) is None  # type: ignore[arg-type]


async def test_run_amd_skips_when_session_has_no_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    session = SimpleNamespace(llm=None, stt=object())
    assert await run_amd(session, UUID(int=2)) is None  # type: ignore[arg-type]


async def test_run_amd_skips_when_session_has_no_stt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    session = SimpleNamespace(llm=FakeLLM(), stt=None)
    assert await run_amd(session, UUID(int=3)) is None  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# category → outcome mapping
# --------------------------------------------------------------------------- #


def test_only_the_two_unreachable_machine_categories_hang_up() -> None:
    assert MACHINE_HANGUP_CATEGORIES == {"machine-vm", "machine-unavailable"}
    # machine-ivr proceeds: AMD has already started IVR navigation and the
    # tree may still route to a person.
    assert AMDCategory.MACHINE_IVR not in MACHINE_HANGUP_CATEGORIES
    assert AMDCategory.UNCERTAIN not in MACHINE_HANGUP_CATEGORIES
    assert AMDCategory.HUMAN not in MACHINE_HANGUP_CATEGORIES


def test_amd_end_reason_maps_to_call_end_reason_values() -> None:
    assert amd_end_reason("machine-vm") == CallEndReason.VOICEMAIL_REACHED.value
    assert (
        amd_end_reason("machine-unavailable") == CallEndReason.MACHINE_UNAVAILABLE.value
    )


async def test_unavailable_business_welcome_is_rechecked_before_hangup(monkeypatch):
    original = _prediction("machine-unavailable")
    original.transcript = "Welcome to Delta Vacations. We're so glad you called."
    _RecordingAMD.result = original
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    session = _session_with_layers()
    session.llm = _GreetingLLM("machine-ivr")
    session._start_ivr_detection = AsyncMock()
    result = await run_amd(session, UUID(int=1))
    assert result.category == AMDCategory.MACHINE_IVR
    assert result.reason == "unavailable_recheck"
    session._start_ivr_detection.assert_awaited_once()


async def test_explicit_unavailable_verdict_is_preserved_after_recheck(monkeypatch):
    original = _prediction("machine-unavailable")
    original.transcript = "This mailbox is full and cannot accept messages."
    _RecordingAMD.result = original
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    session = _session_with_layers()
    session.llm = _GreetingLLM("machine-unavailable")
    result = await run_amd(session, UUID(int=1))
    assert result.category == AMDCategory.MACHINE_UNAVAILABLE


def _break_checker(monkeypatch, session, failure: str) -> None:
    """Make the unavailable recheck fail without giving a verdict."""
    if failure == "provider-error":
        session.llm.chat = Mock(side_effect=RuntimeError("classifier failed"))
    elif failure == "timeout":
        # The check hit its five-second total.
        monkeypatch.setattr(
            ivr_mod, "classify_speech", AsyncMock(side_effect=TimeoutError)
        )


async def test_answered_uncertain_unavailable_recheck_hangs_up(monkeypatch):
    original = _prediction("machine-unavailable")
    original.transcript = "The number you have dialed is not in service."
    _RecordingAMD.result = original
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    session = _session_with_layers()
    session.llm = _GreetingLLM("uncertain")
    session._start_ivr_detection = AsyncMock()
    result = await run_amd(session, UUID(int=1))
    assert result.category == AMDCategory.MACHINE_UNAVAILABLE
    session._start_ivr_detection.assert_not_awaited()


@pytest.mark.parametrize("failure", ["provider-error", "timeout"])
async def test_failed_unavailable_recheck_keeps_listening_as_menu(monkeypatch, failure):
    original = _prediction("machine-unavailable")
    original.transcript = "The number you have dialed is not in service."
    _RecordingAMD.result = original
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)
    session = _session_with_layers()
    session.llm = _GreetingLLM("machine-unavailable")
    _break_checker(monkeypatch, session, failure)
    session._start_ivr_detection = AsyncMock()
    result = await run_amd(session, UUID(int=1))
    assert result.category == AMDCategory.MACHINE_IVR
    assert result.reason == "unavailable_recheck"
    session._start_ivr_detection.assert_awaited_once()


async def test_answered_uncertain_unavailable_recheck_ends_call_without_greeting(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checker answered unsure: keep the unavailable verdict, hang up now."""
    original = _prediction("machine-unavailable")
    original.transcript = "The number you have dialed is not in service."
    _RecordingAMD.result = original
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)

    async def detect(session, call_id, **kwargs):
        session.stt = object()
        session.llm = _GreetingLLM("uncertain")
        session._start_ivr_detection = AsyncMock()
        return await run_amd(session, call_id)

    call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=None, run_amd_override=detect
    )
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [CallEndReason.MACHINE_UNAVAILABLE.value]
    assert session.say_calls == []
    assert session.replies == []
    events = await _amd_events(async_session, call_id)
    assert events[0].payload["category"] == "machine-unavailable"


@pytest.mark.parametrize("verification", ["machine-ivr", "provider-error", "timeout"])
async def test_atlantis_welcome_misclassified_unavailable_keeps_late_menu_alive(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, verification: str
) -> None:
    """The menu arrived one second after the unavailable verdict.

    Exercise the real AMD verification and entrypoint outcome together. A
    machine-ivr recheck, or a recheck that fails without a verdict, must keep
    the call in menu mode. A missing recheck must terminate this call and fail
    the test.
    """
    welcome = (
        "Thank you for calling Atlantis Paradise Island, Bahamas. Your call may "
        "be recorded for quality assurance and training purposes."
    )
    menu = (
        "Please listen carefully as our menu options have recently changed. "
        "For existing reservations made directly with Atlantis, please press one. "
        "To make a new reservation, please press two."
    )
    original = _prediction("machine-unavailable")
    original.transcript = welcome
    _RecordingAMD.result = original
    monkeypatch.setattr(amd_mod, "AMD", _RecordingAMD)

    async def detect(session, call_id, **kwargs):
        session.stt = object()
        session.llm = _GreetingLLM("machine-unavailable")
        if verification == "machine-ivr":
            session.llm = _GreetingLLM(verification)
        else:
            _break_checker(monkeypatch, session, verification)
        session._start_ivr_detection = AsyncMock()
        return await run_amd(session, call_id)

    call_id, ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=None,
        run_amd_override=detect,
        shutdown=False,
    )
    # The later menu turns use a working checker.
    monkeypatch.setattr(ivr_mod, "classify_speech", classify_speech)
    assert ctx.delete_room_calls == 0
    assert ctx.shutdown_calls == []
    assert session.say_calls == []
    assert welcome in session.replies[0]
    events = await _amd_events(async_session, call_id)
    assert events[0].payload["category"] == "machine-ivr"
    assert events[0].payload["reason"] == "unavailable_recheck"

    # The rest of the recording arrives after AMD has returned. It must stay
    # in menu mode, without speaking a disclosure or starting a hangup.
    agent = session.start_options["agent"]
    agent.phone_menu.llm = _GreetingLLM("machine-ivr")
    session.emit_vad_speaking()
    session.emit_user_turn(menu)
    await session.drain_turns()
    assert agent.phone_menu.active
    assert agent.phone_menu.can_navigate
    assert session.say_calls == []
    assert ctx.delete_room_calls == 0
    assert ctx.shutdown_calls == []
    await agent.phone_menu.aclose()


# --------------------------------------------------------------------------- #
# entrypoint wiring
# --------------------------------------------------------------------------- #


class _FakeAmdSession:
    """AgentSession stand-in: event registration, start(), say(), reply."""

    def __init__(self) -> None:
        self.say_calls: list[str] = []
        self.replies: list[str] = []
        self.started = False
        self.agent_state = "listening"
        self.handlers: dict[str, list] = {}
        self.llm = _GreetingLLM("human")
        self.tts = None
        self.turn_tasks: set[asyncio.Task] = set()

    def on(self, event: str):
        def _register(fn):
            self.handlers.setdefault(event, []).append(fn)
            return fn

        return _register

    def emit_user_turn(self, text: str = "Hello.") -> None:
        item = ChatMessage(role="user", content=[text])
        agent = self.start_options.get("agent")
        if agent is None or agent.phone_menu is None:
            self._conversation_item_added(item)
            return

        async def turn() -> None:
            # As LiveKit: a turn the hook stops is dropped (the hook keeps
            # it when it should stay); otherwise the reply adds it.
            try:
                await agent.on_user_turn_completed(ChatContext(), item)
            except StopResponse:
                return
            self._conversation_item_added(item)

        task = asyncio.create_task(turn())
        self.turn_tasks.add(task)
        task.add_done_callback(self.turn_tasks.discard)

    async def drain_turns(self):
        await asyncio.gather(*list(self.turn_tasks))

    def emit_keypress(self, name: str = "send_dtmf") -> None:
        ev = SimpleNamespace(function_calls=[SimpleNamespace(name=name)])
        for fn in self.handlers.get("function_tools_executed", []):
            fn(ev)

    def emit_vad_speaking(self) -> None:
        """VAD heard a voice — no transcript, as with unsupported languages."""
        ev = SimpleNamespace(new_state="speaking", old_state="listening")
        for fn in self.handlers.get("user_state_changed", []):
            fn(ev)

    def generate_reply(self, *, instructions: str, **_kwargs: object) -> Any:
        self.replies.append(instructions)
        return SimpleNamespace()

    async def start(self, **_kwargs: object) -> None:
        self.started = True
        self.start_options = _kwargs
        agent = _kwargs.get("agent")
        if agent is not None:
            # What the agent's running activity gives its hooks.
            agent._activity = SimpleNamespace(session=self)

    def _conversation_item_added(self, item: Any) -> None:
        for fn in self.handlers.get("conversation_item_added", []):
            fn(SimpleNamespace(item=item))

    def clear_user_turn(self) -> None:
        pass

    def say(self, text: str, *, allow_interruptions: bool = True) -> Any:
        self.say_calls.append(text)

        async def _resolve() -> Any:
            # Like LiveKit: waiting for a speech returns its handle.
            return SimpleNamespace(interrupted=False)

        return _resolve()


class _FakeLocalParticipant:
    def __init__(self) -> None:
        self.dtmf: list[tuple[int, str]] = []

    async def publish_dtmf(self, *, code: int, digit: str) -> None:
        self.dtmf.append((code, digit))


class _FakeAmdRoom:
    def __init__(self, name: str, *, disconnect_on_register: bool = False) -> None:
        self.name = name
        self.remote_participants: dict[str, object] = {}
        self.local_participant = _FakeLocalParticipant()
        self._disconnect_on_register = disconnect_on_register

    def on(self, event: str):
        def _register(fn):
            # Mirrors production ordering on a rejected leg: the SIP
            # participant is already gone by the time entrypoint wires its
            # handlers, so the disconnect fires before AMD would start.
            if event == "participant_disconnected" and self._disconnect_on_register:
                fn(
                    SimpleNamespace(
                        identity="sip-callee",
                        kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
                        disconnect_reason=rtc.DisconnectReason.USER_REJECTED,
                    )
                )
            return fn

        return _register


class _FakeAmdCtx:
    def __init__(
        self, metadata: str, room_name: str, *, disconnect_on_register: bool = False
    ) -> None:
        self.job = SimpleNamespace(metadata=metadata)
        self.room = _FakeAmdRoom(
            room_name, disconnect_on_register=disconnect_on_register
        )
        self.proc = SimpleNamespace(userdata={"vad": object()})
        self.shutdown_calls: list[str] = []
        self.delete_room_calls = 0
        self.shutdown_callbacks: list[Any] = []
        # Hang-ups delete the room through RoomService (sip_legs.drop_room).
        self.api = SimpleNamespace(
            room=SimpleNamespace(
                delete_room=self._delete_room_request,
                remove_participant=AsyncMock(),
            )
        )

    async def _delete_room_request(self, _request: Any) -> None:
        await self.delete_room()

    async def connect(self) -> None:
        return None

    def shutdown(self, reason: str = "") -> None:
        self.shutdown_calls.append(reason)

    async def delete_room(self) -> None:
        self.delete_room_calls += 1

    def add_shutdown_callback(self, cb: Any) -> None:
        self.shutdown_callbacks.append(cb)


async def _drive_entrypoint(
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    amd_result: AMDPredictionEvent | None,
    run_amd_override: Any = None,
    disconnect_before_amd: bool = False,
    answered: bool = False,
    classifier: Any = "fake",
    real_amd_models: bool = False,
    shutdown: bool = True,
    org_cfgs: dict | None = None,
    tools: list[str] | None = None,
    fit: Any = None,
    extra_metadata: dict | None = None,
) -> tuple[UUID, _FakeAmdCtx, _FakeAmdSession]:
    """Run ``entrypoint`` with AMD stubbed, then fire the shutdown callback.

    ``shutdown=False`` keeps the call up, for tests that drive later turns:
    shutdown closes the phone menu."""

    org_id = UUID("11111111-2222-3333-4444-555555555555")
    call_id = await _make_call_row(async_session)
    session = _FakeAmdSession()
    # AMD's classifier also backs the menu check; it hears a person.
    models = amd_mod.AMDModels(
        _GreetingLLM("human") if classifier == "fake" else classifier, object()
    )
    models.aclose = AsyncMock()
    session.amd_models = models

    async def _no_org_cfgs(_org_id: UUID | None, *, skip_llm: bool = False) -> dict:
        return org_cfgs or {}

    async def _fake_run_amd(_session: object, _call_id: UUID, **kwargs):
        return amd_result

    async def _no_fit(*_args: object, **_kwargs: object) -> None:
        return None  # no model request from a test: the line is said as written

    monkeypatch.setattr(agent_mod, "fit_first_message", fit or _no_fit)
    monkeypatch.setattr(agent_mod, "resolve_org_configs", _no_org_cfgs)
    monkeypatch.setattr(agent_mod, "build_session", lambda *a, **k: session)
    if not real_amd_models:
        monkeypatch.setattr(agent_mod, "build_amd_models", lambda *a, **k: models)
    monkeypatch.setattr(agent_mod, "run_amd", run_amd_override or _fake_run_amd)

    ctx = _FakeAmdCtx(
        metadata=json.dumps(
            {
                "call_id": str(call_id),
                "organization_id": str(org_id),
                "tools": tools or [],
                "first_message": "Is this a good time?",
                **(extra_metadata or {}),
            }
        ),
        room_name=f"hail-{call_id}",
        disconnect_on_register=disconnect_before_amd,
    )
    if answered:
        ctx.room.remote_participants["caller"] = SimpleNamespace(
            identity=f"caller-{call_id}",
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
            attributes={"sip.callStatus": "active"},
        )

    await entrypoint_under_test(ctx)

    # The job releases after entrypoint returns; run the callback the same
    # way the SDK would so on_call_end lands.
    for cb in ctx.shutdown_callbacks if shutdown else []:
        await cb()
    await asyncio.sleep(0)
    return call_id, ctx, session


def entrypoint_under_test(ctx: Any):
    from hailhq.voicebot.agent import entrypoint

    return entrypoint(ctx)


@pytest.mark.parametrize("answered", [False, True])
async def test_noise_recovery_preserves_recording_lifecycle(
    async_session, monkeypatch, answered
):

    monkeypatch.setattr(recording, "RECORDED_BY", "livekit")
    monkeypatch.setattr(agent_mod, "will_record", AsyncMock(return_value=True))
    monkeypatch.setattr(core_settings, "livekit_url", "wss://test.livekit.cloud")
    monkeypatch.setattr(agent_mod, "mark_call_answered", AsyncMock(return_value=True))
    start = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(agent_mod, "start_recording", start)
    monkeypatch.setattr(agent_mod, "stop_recording", stop)
    recovery = Mock(aclose=AsyncMock())
    monkeypatch.setattr(agent_mod, "ConversationRecovery", Mock(return_value=recovery))

    call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("human"), answered=answered
    )

    assert session.start_options["record"] is False
    assert session.start_options["session_host"] is False
    assert session.start_options["room_options"].audio_input.noise_cancellation
    recovery.start.assert_called_once()
    recovery.aclose.assert_awaited_once()
    if answered:
        start.assert_awaited_once_with(call_id, ctx.room.name, ctx.api)
        stop.assert_awaited_once_with(call_id, ctx.api, ctx.room.name)
    else:
        start.assert_not_awaited()
        stop.assert_not_awaited()


def _cut_off_say(self: Any, text: str, **_kwargs: Any) -> Any:
    """The person hung up while the line played."""
    self.say_calls.append(text)

    class Handle:
        interrupted = True

        def __await__(self):
            return asyncio.sleep(0).__await__()

    return Handle()


@pytest.mark.parametrize(
    ("answered", "category", "cut_off", "told", "saved"),
    [
        (False, "human", False, False, True),
        (True, "human", False, True, True),
        # The database did not take the answer: still recorded.
        (True, "human", False, True, False),
        (True, "human", True, False, True),
        # Voicemail: the call hangs up without a word.
        (True, "machine-vm", False, False, True),
        # A phone menu: the opening waits for a person, who never came.
        (True, "machine-ivr", False, False, True),
    ],
)
async def test_worker_recorder_lifecycle(
    async_session, monkeypatch, answered, category, cut_off, told, saved
):
    """Answered calls start one recorder; its capture stops before shutdown
    runs, and the upload (or the deletion, when the person was not told) runs
    after it. Egress is never used."""
    monkeypatch.setattr(agent_mod, "will_record", AsyncMock(return_value=True))
    if cut_off:
        monkeypatch.setattr(_FakeAmdSession, "say", _cut_off_say)
    monkeypatch.setattr(recording, "RECORDED_BY", "hail")
    monkeypatch.setattr(agent_mod, "mark_call_answered", AsyncMock(return_value=saved))
    order: list[str] = []
    recorder = Mock(
        stop_capture=Mock(side_effect=lambda: order.append("stop_capture")),
        finish=AsyncMock(side_effect=lambda *, told: order.append(f"finish:{told}")),
    )
    start = AsyncMock(return_value=recorder)
    monkeypatch.setattr(agent_mod.CallRecorder, "start", start)
    real_on_call_end = agent_mod.on_call_end

    async def on_call_end(*args, **kwargs):
        order.append("on_call_end")
        return await real_on_call_end(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "on_call_end", on_call_end)
    egress = AsyncMock()
    monkeypatch.setattr(agent_mod, "start_recording", egress)
    monkeypatch.setattr(agent_mod, "stop_recording", egress)

    call_id, ctx, _ = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction(category), answered=answered
    )

    egress.assert_not_awaited()
    if answered:
        start.assert_awaited_once()
        assert start.await_args.args == (call_id, ctx.room)
        role_of = start.await_args.kwargs["role_of"]
        assert role_of(f"human-{call_id}-1") == "handover_contact"
        assert role_of(f"caller-{call_id}") == "caller"
        # finish_call_recording stops it again, for a start that ended late.
        assert order == [
            "stop_capture",
            "on_call_end",
            "stop_capture",
            f"finish:{told}",
        ]
    else:
        start.assert_not_awaited()
        assert order == ["on_call_end"]


def _recording_shutdown(ctx: Any):
    """The shutdown callback that ends with the recording steps."""
    (cb,) = [
        cb
        for cb in ctx.shutdown_callbacks
        if cb.__name__ == "_shutdown_then_finish_recording"
    ]
    return cb


async def test_cancel_during_the_recording_start_wait_reaches_the_caller(
    async_session, monkeypatch
):
    """A job shutdown that cancels the chain while it waits for a slow
    recording start stops it: the start is cancelled first, and the
    CancelledError reaches the caller instead of being swallowed."""
    monkeypatch.setattr(recording, "RECORDED_BY", "hail")
    monkeypatch.setattr(agent_mod, "mark_call_answered", AsyncMock(return_value=True))
    starting = asyncio.Event()
    start_cancelled = asyncio.Event()

    async def slow_start(*_args, **_kwargs):
        starting.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            start_cancelled.set()
            raise

    monkeypatch.setattr(agent_mod.CallRecorder, "start", slow_start)
    ended = asyncio.Event()
    real_on_call_end = agent_mod.on_call_end

    async def on_call_end(*args, **kwargs):
        await real_on_call_end(*args, **kwargs)
        ended.set()

    monkeypatch.setattr(agent_mod, "on_call_end", on_call_end)
    teardown = AsyncMock()
    monkeypatch.setattr(agent_mod, "finish_room_teardown", teardown)

    _call_id, ctx, _ = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("human"),
        answered=True,
        shutdown=False,
    )
    await asyncio.wait_for(starting.wait(), timeout=5)
    shutdown = asyncio.create_task(_recording_shutdown(ctx)())
    await asyncio.wait_for(ended.wait(), timeout=5)
    await asyncio.sleep(0.3)  # into the 6 s wait for the start
    assert not shutdown.done()

    shutdown.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(shutdown, timeout=3)
    assert start_cancelled.is_set()  # the cleanup ran before the re-raise
    teardown.assert_awaited_once()  # the chain's finally blocks still ran


async def test_cancel_during_the_egress_start_wait_still_stops_egress(
    async_session, monkeypatch
):
    """A job shutdown that cancels the chain while an Egress start is slow
    still stops the Egress (LiveKit may have started it), then the
    CancelledError reaches the caller."""
    monkeypatch.setattr(recording, "RECORDED_BY", "livekit")
    monkeypatch.setattr(agent_mod, "will_record", AsyncMock(return_value=True))
    monkeypatch.setattr(core_settings, "livekit_url", "wss://test.livekit.cloud")
    monkeypatch.setattr(agent_mod, "mark_call_answered", AsyncMock(return_value=True))
    starting = asyncio.Event()

    async def slow_start(*_args, **_kwargs):
        starting.set()
        await asyncio.sleep(3600)

    stop = AsyncMock()
    monkeypatch.setattr(agent_mod, "start_recording", slow_start)
    monkeypatch.setattr(agent_mod, "stop_recording", stop)
    ended = asyncio.Event()
    real_on_call_end = agent_mod.on_call_end

    async def on_call_end(*args, **kwargs):
        await real_on_call_end(*args, **kwargs)
        ended.set()

    monkeypatch.setattr(agent_mod, "on_call_end", on_call_end)

    call_id, ctx, _ = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("human"),
        answered=True,
        shutdown=False,
    )
    await asyncio.wait_for(starting.wait(), timeout=5)
    shutdown = asyncio.create_task(_recording_shutdown(ctx)())
    await asyncio.wait_for(ended.wait(), timeout=5)
    await asyncio.sleep(0.3)  # into the 6 s wait for the start
    assert not shutdown.done()

    shutdown.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(shutdown, timeout=3)
    stop.assert_awaited_once_with(call_id, ctx.api, ctx.room.name)


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_a_failed_recording_start_after_a_cancel_still_stops_egress(
    async_session, monkeypatch, failure
):
    """A cancel that hit earlier in the shutdown chain does not turn a
    failed recording start (an error, or a cancel of the start's own) into
    a re-raise: the egress is still stopped."""
    monkeypatch.setattr(recording, "RECORDED_BY", "livekit")
    monkeypatch.setattr(agent_mod, "will_record", AsyncMock(return_value=True))
    monkeypatch.setattr(core_settings, "livekit_url", "wss://test.livekit.cloud")
    monkeypatch.setattr(agent_mod, "mark_call_answered", AsyncMock(return_value=True))
    starting = asyncio.Event()
    fail_start = asyncio.Event()

    async def failing_start(*_args, **_kwargs):
        starting.set()
        await fail_start.wait()
        raise failure("egress start failed")

    stop = AsyncMock()
    monkeypatch.setattr(agent_mod, "start_recording", failing_start)
    monkeypatch.setattr(agent_mod, "stop_recording", stop)
    in_call_end = asyncio.Event()

    async def blocked_on_call_end(*_args, **_kwargs):
        in_call_end.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(agent_mod, "on_call_end", blocked_on_call_end)

    call_id, ctx, _ = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("human"),
        answered=True,
        shutdown=False,
    )
    await asyncio.wait_for(starting.wait(), timeout=5)
    shutdown = asyncio.create_task(_recording_shutdown(ctx)())
    await asyncio.wait_for(in_call_end.wait(), timeout=5)
    shutdown.cancel()  # hits _shutdown; finish_recording runs in a finally
    await asyncio.sleep(0.05)
    fail_start.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(shutdown, timeout=10)
    stop.assert_awaited_once_with(call_id, ctx.api, ctx.room.name)


async def test_worker_recorder_start_error_never_ends_the_call(
    async_session, monkeypatch
):
    """A recorder that raises leaves the call, its shutdown and billing as is."""
    monkeypatch.setattr(recording, "RECORDED_BY", "hail")
    monkeypatch.setattr(agent_mod, "mark_call_answered", AsyncMock(return_value=True))
    monkeypatch.setattr(
        agent_mod.CallRecorder, "start", AsyncMock(side_effect=RuntimeError("boom"))
    )

    call_id, _ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("human"), answered=True
    )

    assert session.say_calls  # the call went on: the agent spoke
    refreshed = await async_session.get(Call, call_id, populate_existing=True)
    assert refreshed.status == "completed"


async def _amd_events(
    async_session: AsyncSession, call_id: UUID, *, wait: bool = True
) -> list[CallEvent]:
    """``wait``: the entrypoint writes the row in the background, so the
    greeting never waits for the database; a call that has not shut down
    may still be writing it."""
    for _ in range(100 if wait else 1):
        events = list(
            (
                await async_session.execute(
                    select(CallEvent).where(
                        CallEvent.call_id == call_id, CallEvent.kind == "amd_result"
                    )
                )
            )
            .scalars()
            .all()
        )
        if events:
            return events
        await asyncio.sleep(0.02)
    return events


@pytest.mark.parametrize(
    "category,end_reason",
    [
        ("machine-vm", CallEndReason.VOICEMAIL_REACHED.value),
        ("machine-unavailable", CallEndReason.MACHINE_UNAVAILABLE.value),
    ],
)
async def test_machine_categories_hang_up_without_speaking(
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    category: str,
    end_reason: str,
) -> None:
    call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction(category)
    )

    # Nothing was said — no disclosure, no first_message, no voicemail left.
    assert session.say_calls == []
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [end_reason]

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "no_answer"
    assert refreshed.end_reason == end_reason


def _voicemail_choice(
    monkeypatch: pytest.MonkeyPatch,
    report: bool,
    key: str | None = None,
    *,
    message: str = "Hi, this is Sam from Northgate Dental. Please call us back.",
    fail: bool = False,
) -> list[str | None]:
    """The agent's voicemail turn, as the model would run it: use
    reached_voicemail with ``key`` (``report`` False: the model never uses
    the tool; ``fail``: the turn raises). The message turn says
    ``message``. Returns the notes the tool gave back."""

    async def _tone_now(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(voicemail_mod, "wait_for_tone", _tone_now)
    notes: list[str | None] = []
    original = _FakeAmdSession.generate_reply

    def generate_reply(
        self: _FakeAmdSession, *, instructions: str, **kwargs: object
    ) -> Any:
        original(self, instructions=instructions, **kwargs)

        if "A voicemail box answered" in instructions:
            self.voicemail_turn = {"instructions": instructions, **kwargs}

        async def turn() -> Any:
            agent = self.start_options["agent"]
            if "A voicemail box answered" in instructions:
                if fail:
                    raise RuntimeError("the line closed")
                if report:
                    notes.append(await agent.voicemail(key))
            if instructions.startswith("The voicemail box is recording now."):
                said = SimpleNamespace(role="assistant", text_content=message)
                return SimpleNamespace(chat_items=[said])
            return SimpleNamespace(chat_items=[])

        # A task, like LiveKit's speech handle: it runs whether or not the
        # caller awaits it (the menu prompt is never awaited).
        return asyncio.ensure_future(turn())

    monkeypatch.setattr(_FakeAmdSession, "generate_reply", generate_reply)
    return notes


async def _call_row(async_session: AsyncSession, call_id: UUID) -> Call:
    row = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(row)
    return row


async def test_voicemail_leaves_the_notice_and_a_message_by_default(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No leave_voicemail in the dispatch (its default, on): every box gets
    a message, whatever the instructions say."""
    notes = _voicemail_choice(monkeypatch, True, "1")
    call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("machine-vm")
    )

    # The key the greeting named, then the AI notice once the tone ended,
    # then the message in a turn of its own, then the hang-up.
    assert ctx.room.local_participant.dtmf == [(1, "1")]
    assert session.say_calls == [AI_DISCLOSURE_LINE]
    assert notes == [None]
    # The turn can only report the box, with the greeting it heard, and the
    # greeting cannot cut it off. It never asks whether to leave a message.
    turn = session.voicemail_turn
    assert turn["tools"] == ["reached_voicemail"]
    assert turn["tool_choice"] == "required"
    assert turn["allow_interruptions"] is False
    assert "hello you have reached" in turn["instructions"]
    assert "Caller instructions" not in turn["instructions"]
    assert session.replies[-1].startswith("The voicemail box is recording now.")
    assert ctx.delete_room_calls == 1
    refreshed = await _call_row(async_session, call_id)
    assert refreshed.end_reason == CallEndReason.VOICEMAIL_REACHED.value
    assert refreshed.status == "completed"


async def test_voicemail_a_model_that_never_reports_still_leaves_the_message(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting decides, not the model: a turn that never uses the tool
    still leaves the message, with no key."""
    _voicemail_choice(monkeypatch, False)
    call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("machine-vm")
    )

    assert ctx.room.local_participant.dtmf == []
    assert session.say_calls == [AI_DISCLOSURE_LINE]
    assert session.replies[-1].startswith("The voicemail box is recording now.")
    refreshed = await _call_row(async_session, call_id)
    assert refreshed.end_reason == CallEndReason.VOICEMAIL_REACHED.value
    assert refreshed.status == "completed"


async def test_voicemail_a_message_turn_that_says_nothing_is_not_left(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model that fails quietly says nothing: with no AI notice on the
    recording either, no message was left, so the call is not answered."""
    _voicemail_choice(monkeypatch, True, message="  ")
    call_id, _ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-vm"),
        extra_metadata={"ai_disclosure": False},
    )

    assert session.say_calls == []

    refreshed = await _call_row(async_session, call_id)
    assert refreshed.status == "no_answer"
    assert refreshed.end_reason == CallEndReason.VOICEMAIL_REACHED.value


async def test_voicemail_a_failed_turn_hangs_up_at_once(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The box hung up, or the session failed: no tone wait on a dead line."""
    _voicemail_choice(monkeypatch, True, fail=True)
    call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("machine-vm")
    )

    assert session.say_calls == []
    assert not any(r.startswith("The voicemail box") for r in session.replies)
    assert ctx.shutdown_calls == [CallEndReason.VOICEMAIL_REACHED.value]
    refreshed = await _call_row(async_session, call_id)
    assert refreshed.status == "no_answer"


async def test_voicemail_set_off_hangs_up_without_asking_the_agent(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _voicemail_choice(monkeypatch, True)
    call_id, ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-vm"),
        extra_metadata={"leave_voicemail": False},
    )

    assert notes == []
    assert session.replies == []
    assert session.say_calls == []
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [CallEndReason.VOICEMAIL_REACHED.value]
    refreshed = await _call_row(async_session, call_id)
    assert refreshed.status == "no_answer"
    assert refreshed.end_reason == CallEndReason.VOICEMAIL_REACHED.value


async def test_voicemail_set_off_behind_a_phone_menu_hangs_up(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _voicemail_choice(monkeypatch, True)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-ivr"),
        classifier=_GreetingLLM("machine-vm"),
        shutdown=False,
        extra_metadata={"leave_voicemail": False},
    )

    session.emit_keypress()
    session.emit_user_turn("Record your message after the tone.")
    await session.drain_turns()
    for _ in range(20):
        if ctx.shutdown_calls:
            break
        await asyncio.sleep(0.01)

    assert notes == []
    assert not any("A voicemail box answered" in r for r in session.replies)
    assert session.say_calls == []
    assert ctx.shutdown_calls == [CallEndReason.VOICEMAIL_REACHED.value]


async def test_voicemail_after_a_phone_menu_takes_the_same_turn(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A menu, then a box that says to speak after the tone: the menu check
    hears voicemail, and the agent's voicemail turn runs on its own task,
    after the menu stops listening."""
    notes = _voicemail_choice(monkeypatch, True)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-ivr"),
        classifier=_GreetingLLM("machine-vm"),
        shutdown=False,
    )
    agent = session.start_options["agent"]

    session.emit_keypress()
    session.emit_user_turn("Record your message after the tone.")
    await session.drain_turns()
    for _ in range(20):
        if notes:
            break
        await asyncio.sleep(0.01)

    assert notes == [None]
    assert session.replies[-1].startswith("The voicemail box is recording now.")
    # The deciding turn reads what the box said, for a key it names.
    assert "Record your message after the tone." in (
        session.voicemail_turn["instructions"]
    )
    assert not agent.phone_menu.active
    assert session.say_calls == [AI_DISCLOSURE_LINE]
    # Hung up after the message, as end_call does.
    assert ctx.shutdown_calls == ["agent_end_call"]


async def test_voicemail_after_the_opening_still_starts_with_the_notice(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsure verdict: the opening, with the AI line, plays over the
    box's greeting, before the tone, so it is not on the recording. The
    message starts with the AI line again, and the box greeting alone never
    makes the call count as answered."""
    _voicemail_choice(monkeypatch, True)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("uncertain"),
        shutdown=False,
    )
    agent = session.start_options["agent"]
    opening = list(session.say_calls)
    assert opening and opening[0].startswith(AI_DISCLOSURE_LINE)
    assert not agent.voicemail.person_spoke

    await agent.voicemail(None)

    assert session.say_calls == [*opening, AI_DISCLOSURE_LINE]
    assert session.replies[-1].startswith("The voicemail box is recording now.")
    assert "not a second notice" in session.replies[-1]
    assert ctx.shutdown_calls == ["agent_end_call"]


async def _unsure_pickup_then(
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    checker: str,
    turns: tuple[str, ...],
    *,
    wait_each: bool = True,
) -> Any:
    """An unsure pickup verdict, the opening, then ``turns`` the agent
    answers (checked by AMD's classifier, which answers ``checker``), then
    a voicemail box, with the setting off. ``wait_each`` False: the box is
    reported while the last check still runs. Returns the call's ctx."""
    _voicemail_choice(monkeypatch, True)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("uncertain"),
        classifier=_GreetingLLM(checker),
        shutdown=False,
        extra_metadata={"leave_voicemail": False},
    )
    agent = session.start_options["agent"]
    assert not agent.voicemail.person_spoke
    for text in turns:
        turn = ChatMessage(role="user", content=[text])
        await agent.on_user_turn_completed(ChatContext(), turn)
        if wait_each and agent.voicemail._person_check is not None:
            await agent.voicemail._person_check
    if not wait_each:
        assert not agent.voicemail._person_check.done()
    await agent.voicemail(None)
    return ctx


async def test_a_real_talk_after_an_unsure_pickup_then_a_box_is_answered(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person check on the agent's first answered turn finds a person:
    a box that takes the call later ends it as answered, so a welcome call
    does not dial again someone who talked."""
    ctx = await _unsure_pickup_then(
        async_session,
        monkeypatch,
        "human",
        ("Yes, this is Sam. Who is calling?",),
        # Reported while the check runs: the report waits for its verdict.
        wait_each=False,
    )
    # Ended as end_call does (completed), never as no answer.
    assert ctx.shutdown_calls == ["agent_end_call"]


async def test_a_box_greeting_in_parts_after_an_unsure_pickup_is_no_answer(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = await _unsure_pickup_then(
        async_session,
        monkeypatch,
        "machine-vm",
        ("Hi, you have reached Sam Lee.", "Please leave a message."),
    )
    assert ctx.shutdown_calls == [CallEndReason.VOICEMAIL_REACHED.value]


async def test_shutdown_stops_the_person_check_before_the_classifier_closes(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("uncertain"),
        shutdown=False,
    )
    handle = session.start_options["agent"].voicemail

    async def forever(_text: str, _earlier: str) -> None:
        await asyncio.Event().wait()

    handle._check_turn = forever
    handle.check_person("Hello, who is this?")
    await asyncio.sleep(0)
    seen: list[bool] = []

    async def close() -> None:
        seen.append(handle._person_check.done())

    session.amd_models.aclose.side_effect = close
    for cb in ctx.shutdown_callbacks:
        await cb()
    assert seen == [True]
    assert handle._person_check.cancelled()


async def test_unavailable_mailbox_never_asks_the_agent(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _voicemail_choice(monkeypatch, True)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("machine-unavailable")
    )

    assert session.replies == []
    assert ctx.shutdown_calls == [CallEndReason.MACHINE_UNAVAILABLE.value]


@pytest.mark.parametrize("category", ["human", "uncertain"])
async def test_non_hangup_categories_speak_the_disclosure(
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    category: str,
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction(category)
    )

    assert session.say_calls == [f"{AI_DISCLOSURE_LINE} Is this a good time?"]
    assert ctx.delete_room_calls == 0
    assert ctx.shutdown_calls == []


async def test_disclosure_follows_the_workspace_voice_language(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request with no language uses the workspace voice's language."""
    from hailhq.voicebot.pipeline import ResolvedLayer

    tts = ResolvedLayer("cartesia", None, {"language": "sv"}, False)
    _call_id, _ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("human"),
        org_cfgs={"tts": tts},
    )
    assert session.say_calls == ["Hej, jag är en AI. Is this a good time?"]


async def test_failed_greeting_is_not_saved_as_no_answer(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A say()/TTS failure after a person answered is not an unanswered call."""

    def broken_say(self: Any, text: str, **kwargs: Any) -> Any:
        raise RuntimeError("tts failed")

    monkeypatch.setattr(_FakeAmdSession, "say", broken_say)
    call_id, ctx, _session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("human")
    )

    assert ctx.delete_room_calls == 0
    assert ctx.shutdown_calls == []
    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status != "no_answer"


# --------------------------------------------------------------------------- #
# machine-ivr: the production failure this branch fixes
# --------------------------------------------------------------------------- #


async def test_amd_is_skipped_when_the_sip_leg_already_disconnected(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a call was rejected, yet AMD still ran
    to its 30s backstop and the job had to be force-cancelled."""
    ran = {"amd": False}

    async def _tracking_run_amd(_session: object, _call_id: UUID, **kwargs):
        ran["amd"] = True

    call_id, _ctx, _session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=None,
        run_amd_override=_tracking_run_amd,
        disconnect_before_amd=True,
    )

    assert ran["amd"] is False
    events = await _amd_events(async_session, call_id)
    assert len(events) == 1
    assert events[0].payload == {
        "category": None,
        "transcript": None,
        "reason": "detection_failed",
        "delay": None,
    }


async def test_ivr_does_not_speak_the_greeting_into_the_menu(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a call recited the disclosure at a "press one /
    press two" menu and pressed nothing, because `session.say` is TTS-only
    and never gives the LLM a turn."""
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("machine-ivr")
    )

    # Nothing spoken at the tree...
    assert session.say_calls == []
    # ...and the LLM got a real turn, which is the only thing that can
    # reach the send_dtmf tool.
    assert len(session.replies) == 1
    assert ctx.shutdown_calls == []


async def test_ivr_reply_carries_the_menu_and_orders_keypresses(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _call_id, _ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-ivr"),
        tools=["send_dtmf"],
    )

    instructions = session.replies[0]
    assert "hello you have reached" in instructions  # the captured menu
    assert "send_dtmf" in instructions
    assert "do not speak" in instructions.lower()


async def test_vad_without_transcript_cannot_confirm_a_person(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VAD alone does not greet at once; PhoneMenu waits a bounded time (test_ivr.py)."""

    _call_id, _ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("machine-ivr")
    )

    session.emit_keypress()
    session.emit_vad_speaking()  # a voice, zero transcripts
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert session.say_calls == []


async def test_greeting_stays_held_until_keys_are_pressed(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Voice activity from the tail of the menu prompt must not trigger it."""
    _call_id, _ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction("machine-ivr")
    )

    session.emit_vad_speaking()  # menu still talking, no keypress yet
    session.emit_user_turn("For any other request, press two.")
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert session.say_calls == []


async def test_greeting_fires_once_across_both_triggers(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _call_id, _ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-ivr"),
        shutdown=False,
    )

    session.emit_keypress()
    for _ in range(3):
        session.emit_vad_speaking()
        session.emit_user_turn("Hola?")
        await asyncio.sleep(0)
    await session.drain_turns()

    assert len(session.say_calls) == 1
    assert session.say_calls[0].startswith(AI_DISCLOSURE_LINE)


async def test_ivr_greeting_is_deferred_to_the_first_person(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disclosure is delayed, never dropped."""
    _call_id, _ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-ivr"),
        shutdown=False,
    )
    assert session.say_calls == []

    session.emit_keypress()
    session.emit_user_turn("Hello, reception.")
    await session.drain_turns()

    assert session.say_calls == [f"{AI_DISCLOSURE_LINE} Is this a good time?"]


async def test_detection_failure_proceeds_like_a_human_answer(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=None
    )

    assert session.say_calls[0].startswith(AI_DISCLOSURE_LINE)
    assert ctx.delete_room_calls == 0


async def test_the_greeting_does_not_wait_for_the_amd_result_row(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow database connection once held the greeting for seconds."""

    written = agent_mod.write_call_event
    release = asyncio.Event()

    async def slow_amd_row(call_id, kind, payload):
        if kind == "amd_result":
            await release.wait()
        await written(call_id, kind, payload)

    monkeypatch.setattr(agent_mod, "write_call_event", slow_amd_row)
    # Before the fix the entrypoint waited here for the row.
    call_id, _ctx, session = await asyncio.wait_for(
        _drive_entrypoint(
            async_session,
            monkeypatch,
            amd_result=_prediction("human"),
            shutdown=False,
        ),
        timeout=10,
    )
    assert len(session.say_calls) == 1
    assert await _amd_events(async_session, call_id, wait=False) == []
    release.set()
    events = await _amd_events(async_session, call_id)
    assert events[0].payload["category"] == "human"


_OPENINGS: list = []


class _RecordedOpening:
    """Stands in for OpeningAudio: records the line it would synthesize."""

    def __init__(self, _session, _agent) -> None:
        self.line: str | None = None
        self.asked: list[str] = []
        self.closed = False
        self.task: asyncio.Task | None = None
        _OPENINGS.append(self)

    def start(self, line) -> None:
        async def run():
            self.line = await line()

        self.task = asyncio.create_task(run())

    def audio_for(self, text):
        # No early audio: the greeting synthesizes as usual.
        self.asked.append(text)

    async def aclose(self) -> None:
        self.closed = True
        if self.task is not None:
            self.task.cancel()


@pytest.mark.parametrize(
    "category", ["human", "uncertain", "machine-vm", "machine-ivr"]
)
async def test_the_opening_is_prepared_after_the_answer_and_used_only_for_a_person(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, category: str
) -> None:

    _OPENINGS.clear()
    monkeypatch.setattr(agent_mod, "OpeningAudio", _RecordedOpening)
    answered = asyncio.Event()

    async def detect(_session, _call_id, **_kwargs):
        # AMD listens after the answer: let the line be prepared meanwhile.
        for _ in range(100):
            if _OPENINGS and _OPENINGS[0].line:
                break
            await asyncio.sleep(0.01)
        answered.set()
        return _prediction(category)

    _call_id, _ctx, session = await asyncio.wait_for(
        _drive_entrypoint(
            async_session,
            monkeypatch,
            amd_result=None,
            run_amd_override=detect,
            answered=True,
            shutdown=False,
        ),
        timeout=10,
    )
    assert answered.is_set()
    (opening,) = _OPENINGS
    assert opening.closed
    if category in ("human", "uncertain"):
        # The prepared line is the line the greeting says.
        assert opening.asked == session.say_calls == opening.line
    else:
        assert opening.asked == []
        assert session.say_calls == []


async def test_a_slow_greeting_fit_never_holds_the_opening(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person answers while Hail's model is still fitting the greeting:
    the line is said as written, at once, and the fit is cancelled."""
    _OPENINGS.clear()
    monkeypatch.setattr(agent_mod, "OpeningAudio", _RecordedOpening)
    fit_cancelled = asyncio.Event()

    async def slow_fit(*_args: object, **_kwargs: object) -> str:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            fit_cancelled.set()
            raise
        return "A good time?"

    async def detect(_session, _call_id, **_kwargs):
        await asyncio.sleep(0.05)  # a short listen after the answer
        return _prediction("human")

    _call_id, _ctx, session = await asyncio.wait_for(
        _drive_entrypoint(
            async_session,
            monkeypatch,
            amd_result=None,
            run_amd_override=detect,
            answered=True,
            shutdown=False,
            fit=slow_fit,
        ),
        timeout=5,
    )
    # The greeting did not wait for the fit (an hour long): the line as
    # written, and the fit cancelled, with the early audio it held.
    (opening,) = _OPENINGS
    line = f"{AI_DISCLOSURE_LINE} Is this a good time?"
    assert session.say_calls == [line]
    assert opening.asked == [line]
    assert fit_cancelled.is_set()
    assert opening.closed


def _count_amd_models(monkeypatch, models) -> list:
    """Hand ``models`` to the entrypoint and count the builds."""

    built: list = []
    monkeypatch.setattr(
        agent_mod, "build_amd_models", lambda *a, **k: built.append(1) or models
    )
    return built


def _record_after_entrypoint(monkeypatch, seen: dict, models) -> None:
    """Note whether the classifier was closed before shutdown callbacks run."""
    import sys

    from hailhq.voicebot.agent import entrypoint

    async def run_then_check(ctx):
        await entrypoint(ctx)
        seen["closed_before_shutdown"] = models.aclose.await_count

    monkeypatch.setattr(sys.modules[__name__], "entrypoint_under_test", run_then_check)


async def test_menu_check_reuses_amd_classifier_until_call_end(
    async_session, monkeypatch
):
    """One classifier per call: AMD's chain backs the menu check and closes
    at call end, after the menu."""
    models = amd_mod.AMDModels(_GreetingLLM("machine-ivr"), object())
    models.aclose = AsyncMock()
    built = _count_amd_models(monkeypatch, models)
    seen: dict = {}
    _record_after_entrypoint(monkeypatch, seen, models)
    _, _ctx, session = await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction("machine-ivr"),
        real_amd_models=True,
    )
    assert built == [1]
    assert session.start_options["agent"].phone_menu.llm is models.llm
    assert seen == {"closed_before_shutdown": 0}
    models.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    "category", ["human", "uncertain", "machine-vm", "machine-unavailable", None]
)
async def test_classifier_closes_once_at_call_end_on_every_path(
    async_session, monkeypatch, category
):
    """The classifier closes in one place: shutdown, once per call."""
    models = amd_mod.AMDModels(_GreetingLLM("human"), object())
    models.aclose = AsyncMock()
    _count_amd_models(monkeypatch, models)
    seen: dict = {}
    _record_after_entrypoint(monkeypatch, seen, models)
    await _drive_entrypoint(
        async_session,
        monkeypatch,
        amd_result=_prediction(category) if category else None,
        real_amd_models=True,
    )
    assert seen == {"closed_before_shutdown": 0}
    models.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    "category",
    ["human", "uncertain", "machine-ivr", "machine-vm", "machine-unavailable"],
)
async def test_amd_result_event_written_on_every_path(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, category: str
) -> None:
    call_id, _ctx, _session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction(category)
    )

    events = await _amd_events(async_session, call_id)
    assert len(events) == 1
    assert events[0].payload == {
        "category": category,
        "transcript": "hello you have reached",
        "reason": "test",
        "delay": 0.1,
    }


async def test_amd_result_event_written_when_detection_failed(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_id, _ctx, _session = await _drive_entrypoint(
        async_session, monkeypatch, amd_result=None
    )

    events = await _amd_events(async_session, call_id)
    assert len(events) == 1
    assert events[0].payload == {
        "category": None,
        "transcript": None,
        "reason": "detection_failed",
        "delay": None,
    }


def test_menu_prompt_without_keys_waits_then_ends_on_repeats():
    """A call that cannot press keys waits through hold messages, and ends
    only when the same menu repeats."""
    without = ivr_navigation_instructions("Press 1 for sales.", ["end_call"])
    assert "cannot press keys" in without
    assert "three times" in without


async def test_a_one_word_pickup_is_a_person_without_the_classifier(monkeypatch):
    """Production options, time scaled 10x: speech within the limit, then
    silence and no transcript, settles as a person."""
    llm = _GreetingLLM("machine-vm")
    classifier = await _timed_classifier(monkeypatch, llm)
    try:
        classifier.on_user_speech_started()
        # Set the length directly: a sleep can overshoot on a busy runner.
        classifier._speech_started_at -= amd_mod.SHORT_PICKUP_SPEECH_SECONDS * 0.06
        classifier.on_user_speech_ended(silence_duration=0)
        await asyncio.wait_for(classifier._verdict_ready.wait(), timeout=0.5)
        assert classifier._verdict_result.category == AMDCategory.HUMAN
        assert classifier._verdict_result.reason == "short_greeting"
        assert llm.transcripts == []
    finally:
        await classifier.close()


async def test_a_short_pickup_with_a_transcript_goes_to_the_classifier(monkeypatch):
    """A recording can open with a short word. Once its text is there, the
    classifier decides, not the length."""
    llm = _GreetingLLM("machine-vm")
    classifier = await _timed_classifier(monkeypatch, llm)
    try:
        classifier.on_user_speech_started()
        # Set the length directly: a sleep can overshoot on a busy runner.
        classifier._speech_started_at -= amd_mod.SHORT_PICKUP_SPEECH_SECONDS * 0.06
        classifier.on_user_speech_ended(silence_duration=0)
        classifier.push_text("Hi, leave a message after the tone.")
        classifier.on_end_of_turn()
        await asyncio.wait_for(classifier._verdict_ready.wait(), timeout=0.5)
        assert classifier._verdict_result.category == AMDCategory.MACHINE_VM
        assert classifier._verdict_result.reason == "llm"
    finally:
        await classifier.close()


async def test_speech_over_the_limit_is_never_a_person_by_length(monkeypatch):
    llm = _GreetingLLM("machine-vm")
    classifier = await _timed_classifier(monkeypatch, llm)
    try:
        classifier.on_user_speech_started()
        classifier._speech_started_at -= amd_mod.SHORT_PICKUP_SPEECH_SECONDS * 0.15
        classifier.on_user_speech_ended(silence_duration=0)
        await asyncio.sleep(amd_mod.SHORT_PICKUP_SILENCE_SECONDS * 0.1 * 1.5)
        verdict = classifier._verdict_result
        assert verdict is None or verdict.reason != "short_greeting"
    finally:
        await classifier.close()


@pytest.mark.parametrize("category", ["human", "machine-vm"])
async def test_a_recording_starts_only_after_the_opening_says_so(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, category: str
) -> None:
    """When the agent's opening says the call is recorded, the recording
    starts once that part has played; a call that never heard it is not
    recorded."""
    monkeypatch.setattr(recording, "RECORDED_BY", "livekit")
    monkeypatch.setattr(agent_mod, "will_record", AsyncMock(return_value=True))
    monkeypatch.setattr(core_settings, "livekit_url", "wss://test.livekit.cloud")
    monkeypatch.setattr(agent_mod, "mark_call_answered", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_mod, "will_record", AsyncMock(return_value=True))
    order: list[str] = []
    say = _FakeAmdSession.say

    def said(self, text, **kwargs):
        handle = say(self, text, **kwargs)

        async def played() -> None:
            await handle
            order.append(f"played:{text}")

        return played()

    async def start(*_args: object) -> None:
        order.append("record")

    monkeypatch.setattr(_FakeAmdSession, "say", said)
    monkeypatch.setattr(agent_mod, "start_recording", start)
    monkeypatch.setattr(agent_mod, "stop_recording", AsyncMock())

    await _drive_entrypoint(
        async_session, monkeypatch, amd_result=_prediction(category), answered=True
    )
    told = f"Hi, I'm an AI. {spoken_lines(None).recording_notice}"
    if category == "human":
        # Told first; the recording starts in the background after it.
        assert order[0] == f"played:{told}"
        assert sorted(order[1:]) == ["played:Is this a good time?", "record"]
    else:
        assert order == []


async def test_menu_keypad_tool_swaps_livekits_and_keeps_keys_out_of_its_answer() -> (
    None
):
    """LiveKit's phone menu tool answers with the keys it pressed and calls
    a failed press a success. Hail's stand-in, under the same name, answers
    without the keys and raises on a failed press (the event says ok false)."""
    from livekit.agents import ToolError
    from livekit.agents.beta.tools import send_dtmf_events as livekit_tool

    pressed: list[str] = []

    async def _send(key: str) -> None:
        pressed.append(key)

    session = SimpleNamespace(_tools=[livekit_tool])
    amd_mod.use_hail_menu_keys(session, _send)
    ours = session._tools[0]
    assert ours is not livekit_tool
    assert ours.info.name == "send_dtmf_events"
    # Once swapped, a second call leaves it alone.
    amd_mod.use_hail_menu_keys(session, _send)
    assert session._tools[0] is ours

    answer = await ours(events=["4", "4", "8", "8"])
    assert pressed == ["4", "4", "8", "8"]
    assert "4" not in answer and "8" not in answer

    async def _broken(key: str) -> None:
        raise RuntimeError(f"could not send {key}")

    failing = amd_mod.menu_keypad_tool(_broken)
    with pytest.raises(ToolError) as refused:
        await failing(events=["4", "4"])
    assert "4" not in str(refused.value)
    with pytest.raises(ToolError):
        await amd_mod.menu_keypad_tool(None)(events=["1"])

    # Stopped part way: the menu holds the first key, so the answer says some
    # keys went out.
    sent: list[str] = []

    async def _cut_short(key: str) -> None:
        if sent:
            raise RuntimeError("line lost")
        sent.append(key)

    with pytest.raises(ToolError, match="Only some of the keys"):
        await amd_mod.menu_keypad_tool(_cut_short)(events=["4", "4"])


def test_without_a_key_handle_livekits_menu_tool_stays() -> None:
    """With no way to press keys through Hail, the swap is skipped: a
    stand-in could press nothing, and LiveKit's tool still can."""
    from livekit.agents.beta.tools import send_dtmf_events as livekit_tool

    session = SimpleNamespace(_tools=[livekit_tool])
    amd_mod.use_hail_menu_keys(session, None)
    assert session._tools == [livekit_tool]


async def test_the_menu_keypad_tool_is_swapped_before_the_detector_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiveKit's detector adds its keypad tool and resumes speech inside
    ``execute()``; closing it awaits, and a menu turn that ends then gets a
    reply with the tools of that moment. The swap happens before the close."""
    from livekit.agents.beta.tools import send_dtmf_events as livekit_tool

    seen_at_close: list[Any] = []

    class _MenuAMD(_RecordingAMD):
        async def execute(self) -> AMDPredictionEvent:
            session._tools.append(livekit_tool)
            return _prediction("machine-ivr")

        async def __aexit__(self, *_exc: object) -> None:
            seen_at_close.extend(session._tools)

    async def _send(key: str) -> None:
        pass

    monkeypatch.setattr(amd_mod, "AMD", _MenuAMD)
    session = _session_with_layers()
    session._tools = []
    await run_amd(session, UUID(int=1), send_key=_send)  # type: ignore[arg-type]
    assert seen_at_close and livekit_tool not in seen_at_close
    assert [t.info.name for t in session._tools] == ["send_dtmf_events"]
    assert session._tools[0] is not livekit_tool
