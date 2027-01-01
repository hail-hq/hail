"""Tests for ``hailhq.voicebot.agent``.

Mix of pure unit (parse_metadata, on_call_end) and behavioral
(``AgentSession.run(user_input=...)``) per the LiveKit Agents skill: voice-agent
behavior is code, so behavioral coverage is mandatory.

The behavioral test runs in **text mode** (no audio in/out), which lets us
skip VAD/STT/TTS entirely, verified 2026-04-28 against
``docs.livekit.io/agents/build/testing/``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import InvalidToken
from hailhq.core.agent_tools import (
    list_contacts,
    read_email,
    send_email,
    send_sms,
    transfer_call,
)
from hailhq.core.agent_tools.registry import call_tools
from hailhq.core.agent_tools.spec import BridgeRoute
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.directory import DirectoryEntry
from hailhq.core.disclosure import LINE_TELLS_RECORDING
from hailhq.core.models import (
    Call,
    CallBalanceHold,
    CallEvent,
    PhoneNumber,
    UsageEvent,
)
from hailhq.core.phone_checks import PHONE_CHECK_RING_SECONDS, PHONE_CHECK_SETUP_SECONDS
from hailhq.core.pool import CALL_META_FROM_POOL
from hailhq.core.prompts import (
    PRIVACY_REMINDER,
    TOOL_LINES,
    build_email_instructions,
    call_language_section,
    fit_to_tools,
    greeting_cut_check_instructions,
    greeting_fit_instructions,
    other_party_section,
    welcome_call_instructions,
)
from hailhq.core.schemas import TRANSCRIPT_ERASED_META
from hailhq.core.welcome_calls import SAMPLE_STEP_META, WELCOME_CALL_META, hail_pays
from hailhq.core.welcome_calls import dispatch_metadata as welcome_dispatch_metadata
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import ring_room
from hailhq.voicebot.agent import (
    AI_DISCLOSURE_LINE,
    SIP_CALL_STATUS_ACTIVE,
    SIP_CALL_STATUS_ATTRIBUTE,
    SOFT_CAP_END_REASON,
    VOICE_PREAMBLE,
    _sanitize_tts_stream,
    attach_event_handlers,
    blends_greeting,
    build_instructions,
    build_tools_safely,
    cut_only_repeats,
    disconnect_reason_to_status,
    entrypoint,
    fit_cut,
    fit_first_message,
    handle_sip_disconnect,
    is_sip_answer_signal,
    json_object,
    make_agent_bridge,
    make_agent_hangup,
    make_agent_send_dtmf,
    make_bridge_cancel,
    mark_call_answered,
    on_call_end,
    opening_clauses,
    opening_instructions,
    opening_parts,
    opening_words,
    other_party_text,
    parse_metadata,
    soft_cap_announce_and_hangup,
    speak_greeting,
    speech_text,
    without_trial_extend,
)
from hailhq.voicebot.amd import IVR_TOOL_LINES, ivr_navigation_instructions
from hailhq.voicebot.forward_ring import forward_identity
from hailhq.voicebot.recording import recording_told
from hailhq.voicebot.spoken_lines import SPOKEN_LINES, spoken_lines
from hailhq.voicebot.tools import _record_outcome as tools_record_outcome
from livekit import rtc
from livekit.agents import Agent, AgentSession
from livekit.api import SipCallError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ._fakes import (
    FakeAnnouncingSession,
    FakeBridgeSession,
    FakeJobContext,
    FakeLLM,
    FakeParticipant,
    FakeRoom,
    fake_room,
)

CALL_ID = UUID("22222222-3333-4444-5555-666666666666")


@pytest.fixture(autouse=True)
def _short_handover_settle(monkeypatch):
    """The bridge waits HANDOVER_SETTLE_SECONDS after the contact speaks."""

    monkeypatch.setattr(agent_mod, "HANDOVER_SETTLE_SECONDS", 0.05)


def test_metadata_parser_handles_missing_optional_fields() -> None:
    """Optional fields default cleanly; only ``call_id`` is required."""
    raw_min = '{"call_id": "11111111-1111-1111-1111-111111111111"}'
    parsed = parse_metadata(raw_min)
    assert parsed["call_id"] == UUID("11111111-1111-1111-1111-111111111111")
    assert parsed.get("system_prompt") is None
    assert parsed.get("llm") is None
    assert parsed.get("first_message") is None


def test_metadata_parser_rejects_missing_call_id() -> None:
    with pytest.raises(ValueError, match="call_id"):
        parse_metadata("{}")


def test_metadata_parser_rejects_empty_string() -> None:
    """Empty/None metadata is treated as ``{}`` -> missing ``call_id``."""
    with pytest.raises(ValueError, match="call_id"):
        parse_metadata(None)


# --------------------------------------------------------------------------- #
# Voice-call instruction assembly (Bug 2, agent must not claim to be text-based)
# --------------------------------------------------------------------------- #


def test_build_instructions_uses_the_selected_spoken_language() -> None:
    assert "Speak in French." in build_instructions("Welcome the user", language="fr")
    # No (or an unknown) language: the call runs in English.
    for language in (None, "invalid"):
        out = build_instructions("Welcome the user", language=language)
        assert call_language_section("English") in out


def test_build_instructions_names_the_switch_only_with_its_tool() -> None:
    for tools in (["end_call"], ["end_call", "switch_language"]):
        out = build_instructions("Welcome the user", language="de", tool_names=tools)
        can = "switch_language" in tools
        assert call_language_section("German", can_switch=can) in out
        assert ("switch_language" in out) is can
        assert out.endswith(PRIVACY_REMINDER)
    assert "Hail" not in call_language_section("German")


def test_build_instructions_names_the_languages_the_call_follows() -> None:
    out = build_instructions("Welcome the user", language="en", also=["zh", "xx"])
    assert call_language_section("English", ["Chinese"]) in out
    assert out.endswith(PRIVACY_REMINDER)


def test_build_instructions_keeps_privacy_reminder_last_with_language() -> None:
    out = build_instructions("Welcome the user", language="fr", other_party="Bob")
    assert out.endswith(PRIVACY_REMINDER)
    assert out.index("Bob") < out.index("Speak in French.")


def test_build_instructions_prepends_preamble_to_caller_prompt() -> None:
    """The fixed voice preamble always leads; the caller prompt follows it."""
    caller = "You are calling Dr. Lee's office to book a teeth cleaning."
    out = build_instructions(caller)

    assert out.startswith(VOICE_PREAMBLE)
    assert caller in out
    # Preamble precedes the caller prompt, it frames, never gets replaced.
    assert out.index(VOICE_PREAMBLE) < out.index(caller)


def test_build_instructions_present_without_caller_prompt() -> None:
    """A missing/empty caller prompt still yields the voice framing.

    This is the exact condition behind the bug: no caller framing → the model
    defaulted to a generic chat-assistant self-concept.
    """
    # A call with no language runs in English (call_language_section).
    expected = (
        f"{VOICE_PREAMBLE}\n\n{call_language_section('English')}"
        f"\n\n{PRIVACY_REMINDER}"
    )
    assert build_instructions(None) == expected
    assert build_instructions("") == expected
    assert VOICE_PREAMBLE.strip(), "preamble must be non-empty"


def test_build_instructions_adds_caller_boundary_header() -> None:
    """A caller prompt is appended under its own header so its Markdown
    sections never collide with the preamble's `#` sections."""
    caller = "You are calling Dr. Lee's office to book a teeth cleaning."
    out = build_instructions(caller)

    assert "# Caller instructions" in out
    assert out.index("# Caller instructions") < out.index(caller)


def test_build_instructions_composes_for_a_mode_b_call_with_a_prompt() -> None:
    """A mode B dispatch (BYO ``llm``) that also carries a ``system_prompt``
    gets the same composition as mode A: preamble first, caller prompt after.

    This is the combination `POST /calls` now accepts, nothing here is
    mode-aware, which is why no voicebot change was needed for it.
    """
    caller = "You are calling Dr. Lee's office to book a teeth cleaning."
    raw = json.dumps(
        {
            "call_id": "11111111-1111-1111-1111-111111111111",
            "system_prompt": caller,
            "llm": {
                "base_url": "https://byo.example.com/v1",
                "api_key": "k",
                "model": "m",
            },
        }
    )
    metadata = parse_metadata(raw)
    assert metadata["llm"]["model"] == "m"  # this really is a mode B call

    out = build_instructions(metadata.get("system_prompt"))

    assert out.startswith(VOICE_PREAMBLE)
    assert caller in out
    assert out.index(VOICE_PREAMBLE) < out.index(caller)


def test_voice_preamble_frames_the_channel() -> None:
    """The preamble explicitly addresses the observed failure modes."""
    low = VOICE_PREAMBLE.lower()
    # Forbids the exact phrasing the agent used on the bad call.
    assert "text-based" in low
    # Establishes the telephone/voice channel.
    assert "telephone" in low or "phone call" in low
    assert "speech-to-text" in low and "text-to-speech" in low
    # Never claim to be human.
    assert "human" in low
    # No emoji, the real TTS fix (stripping the stored transcript would not
    # change what the LLM hands the TTS engine).
    assert "emoji" in low


def test_voice_preamble_requires_confirmation_before_sending() -> None:
    """Guardrails must require the agent to confirm before sending a message.

    Regression for an agent tool (send_sms/send_email) firing without the
    other party ever agreeing to what would be sent.
    """
    from hailhq.core.agent_tools import send_email, send_sms

    for spec in (send_sms.SPEC, send_email.SPEC):
        lowered = spec.description.lower()
        assert "before sending" in lowered
        assert "confirmation" in lowered


class _FakeSession:
    def __init__(self) -> None:
        self.handlers: dict[str, object] = {}

    def on(self, event_name: str):
        def _register(fn):
            self.handlers[event_name] = fn
            return fn

        return _register


async def _make_call_row(session: AsyncSession) -> UUID:
    """Insert a phone_number + queued call against a synthetic org_id."""
    org_id = UUID("11111111-2222-3333-4444-555555555555")

    pn = PhoneNumber(
        organization_id=org_id,
        e164="+14155551234",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_test",
        provisioning_state="active",
    )
    session.add(pn)
    await session.flush()

    call = Call(
        organization_id=org_id,
        from_number_id=pn.id,
        from_e164=pn.e164,
        to_e164="+14155559999",
        voice_config={"stt": "deepgram", "tts": "cartesia"},
        status="dialing",
    )
    session.add(call)
    await session.commit()
    await session.refresh(call)
    return call.id


class _FakeRoom:
    """Minimal ctx.room: entrypoint registers event handlers and scans
    current participants before the provider-config resolve we're testing."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.remote_participants: dict[str, object] = {}

    def on(self, _event: str):
        def _register(fn):
            return fn

        return _register


class _FakeEntrypointCtx:
    """Enough of JobContext to drive entrypoint() to the org-config resolve.

    entrypoint reads ctx.job.metadata, awaits ctx.connect(), wires
    ctx.room.on(...), scans ctx.room.remote_participants, reads
    ctx.proc.userdata['vad'], and on the provider_key_error path calls
    ctx.shutdown(reason=...). We record shutdown reasons to assert the
    clean fail-fast path ran.
    """

    def __init__(self, metadata: str, room_name: str) -> None:
        self.job = SimpleNamespace(metadata=metadata)
        self.room = _FakeRoom(room_name)
        self.proc = SimpleNamespace(userdata={"vad": object()})
        self.shutdown_calls: list[str] = []

    async def connect(self) -> None:
        return None

    def add_shutdown_callback(self, _callback: Any) -> None:
        pass

    def shutdown(self, reason: str = "") -> None:
        self.shutdown_calls.append(reason)


async def test_entrypoint_org_config_load_failure_finalizes_cleanly(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decrypt failure loading the org's BYO config (the real trigger being
    a HAIL_PROVIDER_SECRET_KEY rotation invalidating stored ciphertext) must
    fail fast as provider_key_error (finalizing the Call row via on_call_end)
    and must NOT propagate raw out of entrypoint() and leak the number."""

    org_id = UUID("11111111-2222-3333-4444-555555555555")
    call_id = await _make_call_row(async_session)

    async def _boom(_org_id: UUID | None, *, skip_llm: bool = False) -> dict:
        raise InvalidToken("stale ciphertext after key rotation")

    monkeypatch.setattr(agent_mod, "resolve_org_configs", _boom)

    ctx = _FakeEntrypointCtx(
        metadata=json.dumps({"call_id": str(call_id), "organization_id": str(org_id)}),
        room_name=f"hail-{call_id}",
    )

    # A phone leg is up: shutdown alone would leave it on a silent line.
    ctx.room.remote_participants = {
        "caller": SimpleNamespace(
            identity="caller",
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
            attributes={},
        )
    }
    ctx.api = SimpleNamespace(room=SimpleNamespace(delete_room=AsyncMock()))

    # Returns cleanly (the InvalidToken is converted, not propagated).
    await entrypoint(ctx)  # type: ignore[arg-type]

    assert ctx.shutdown_calls == ["provider_key_error"]
    ctx.api.room.delete_room.assert_awaited_once()

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "failed"
    assert refreshed.end_reason == "provider_key_error"


async def test_provider_key_exit_after_a_walk_stops_its_recording_first(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ring ran (and started the recording), then the agent's session
    could not be built: the recording stops before the call row is closed,
    and is saved after."""
    call_id = await _make_call_row(async_session)
    events: list[str] = []
    monkeypatch.setattr(agent_mod.call_recording, "RECORDED_BY", "hail")

    class Recorder:
        def stop_capture(self) -> None:
            events.append("stop_capture")

        async def finish(self, *, told: bool) -> None:
            events.append("finish")

    async def walked(_ctx, metadata, bridge_state, *_a, **_k):
        started = asyncio.get_running_loop().create_future()
        started.set_result(Recorder())
        bridge_state["recording_task"] = started
        # The agent step's metadata: a language build_session cannot use.
        return {**metadata, "voice_config": {"language": {"bad": "shape"}}}

    real_end = agent_mod.on_call_end

    async def on_end(*a, **k):
        events.append("call_end")
        await real_end(*a, **k)

    monkeypatch.setattr(agent_mod, "_walk_flow", walked)
    monkeypatch.setattr(agent_mod, "on_call_end", on_end)
    flow = _ring_first_metadata()["flow"]
    ctx = _FakeEntrypointCtx(
        metadata=json.dumps(
            {
                "call_id": str(call_id),
                "direction": "inbound",
                "flow": flow,
                "flow_step": "ring",
            }
        ),
        room_name=f"hail-{call_id}",
    )
    ctx.room.remote_participants = {
        "caller": SimpleNamespace(
            identity="caller",
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
            attributes={},
        )
    }
    ctx.api = SimpleNamespace(room=SimpleNamespace(delete_room=AsyncMock()))
    await entrypoint(ctx)  # type: ignore[arg-type]
    assert ctx.shutdown_calls == ["provider_key_error"]
    assert events == ["stop_capture", "call_end", "stop_capture", "finish"]


async def test_entrypoint_build_session_type_error_finalizes_cleanly(
    async_session: AsyncSession,
) -> None:
    """A malformed ``voice_config.language`` (a dict instead of a string
    code, e.g. a direct LiveKit dispatch with hand-crafted metadata) makes
    ``build_session``'s ``SUPPORTED_LANGUAGES`` membership check raise
    ``TypeError`` (unhashable type). That must fail fast as
    provider_key_error too, not escape ``entrypoint()`` raw and leak the pool
    number, same leak class as the InvalidToken case above, just raised
    from inside build_session (called within the same guarded block) instead
    of from resolve_org_configs."""
    call_id = await _make_call_row(async_session)

    ctx = _FakeEntrypointCtx(
        metadata=json.dumps(
            {
                "call_id": str(call_id),
                "voice_config": {"language": {"unexpected": "shape"}},
            }
        ),
        room_name=f"hail-{call_id}",
    )

    # Returns cleanly (the TypeError is converted, not propagated).
    await entrypoint(ctx)  # type: ignore[arg-type]

    assert ctx.shutdown_calls == ["provider_key_error"]

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "failed"
    assert refreshed.end_reason == "provider_key_error"


async def test_agent_session_run_emits_assistant_message() -> None:
    """Behavioral: one user turn yields at least one assistant message.

    Text-mode ``run(user_input=...)`` skips STT/TTS, so we only need an
    LLM. Asserts both: (1) the system_prompt from metadata is wired into the
    Agent's ``instructions``, and (2) the assistant produces a reply.
    """
    instructions = "You are Hail, a helpful agent."
    fake_llm = FakeLLM(reply="ack: hello back")

    async with AgentSession(llm=fake_llm) as session:
        agent = Agent(instructions=instructions)
        await session.start(agent=agent)
        result = await session.run(user_input="hello")

        assert agent.instructions == instructions
        result.expect[:].contains_message(role="assistant")


async def test_attach_event_handlers_ignores_non_message_items() -> None:
    session = _FakeSession()
    call_id = UUID("11111111-1111-1111-1111-111111111111")

    event_tasks = attach_event_handlers(session, call_id)
    on_item = session.handlers["conversation_item_added"]

    on_item(SimpleNamespace(item=SimpleNamespace()))

    assert not event_tasks


async def test_call_event_written_for_user_turn(async_session: AsyncSession) -> None:
    """Behavioral DB test: one round-trip writes a ``user_turn`` row.

    The ``async_session`` fixture installs the test sessionmaker into
    ``hailhq.core.db._sessionmaker`` so the production
    :func:`session_scope` used by ``write_call_event`` writes to the test
    database transparently.
    """
    call_id = await _make_call_row(async_session)
    fake_llm = FakeLLM(reply="ack")

    async with AgentSession(llm=fake_llm) as session:
        event_tasks = attach_event_handlers(session, call_id)
        agent = Agent(instructions="test")
        await session.start(agent=agent)
        await session.run(user_input="hello")

    # Drain pending row writes; handlers schedule via asyncio.ensure_future.
    if event_tasks:
        await asyncio.gather(*list(event_tasks), return_exceptions=True)

    rows = (
        (
            await async_session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "user_turn"
                )
            )
        )
        .scalars()
        .all()
    )
    assert rows, "expected a user_turn call_events row to be written"
    payload = rows[0].payload
    assert payload.get("role") == "user"
    assert "hello" in (payload.get("text") or "")


async def test_on_call_end_marks_call_completed(async_session: AsyncSession) -> None:
    """``on_call_end`` finalizes the row: status=completed + ended_at set."""
    call_id = await _make_call_row(async_session)
    before = datetime.now(timezone.utc)

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    # Re-read in a fresh select (the row was updated in another session).
    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    # Avoid stale identity-map data.
    await async_session.refresh(refreshed)
    assert refreshed.status == "completed"
    assert refreshed.ended_at is not None
    assert refreshed.ended_at >= before
    # v1 stub: recording_s3_key stays None.
    assert refreshed.recording_s3_key is None


@pytest.mark.parametrize(
    "hung_up,seconds",
    [(-20, 40), (-61, 0), (3600, 60)],
    ids=["hang-up", "before the answer", "never after now"],
)
async def test_on_call_end_takes_the_time_of_the_hang_up(
    async_session: AsyncSession, hung_up: int, seconds: int
) -> None:
    """The row and the bill end at the hang-up, never before the answer and
    never after the shutdown."""
    now = datetime.now(timezone.utc)
    answered = now - timedelta(seconds=60)
    call_id = await _make_call_row(async_session)
    await async_session.execute(
        update(Call).where(Call.id == call_id).values(answered_at=answered)
    )
    async_session.add(
        CallBalanceHold(
            call_id=call_id, cents=500, hold_until=now + timedelta(minutes=10)
        )
    )
    await async_session.commit()
    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        ended_at=now + timedelta(seconds=hung_up),
    )
    ended = await async_session.scalar(select(Call.ended_at).where(Call.id == call_id))
    assert abs((ended - answered).total_seconds() - seconds) < 5
    units = await async_session.scalar(
        select(UsageEvent.units).where(UsageEvent.ref == str(call_id))
    )
    assert abs((units or 0) - seconds * 1000) < 5000
    # With no usage row to price, the hold goes back at once.
    held = (await async_session.scalars(select(CallBalanceHold.call_id))).all()
    assert held == ([call_id] if seconds else [])


async def test_on_call_end_inserts_usage_event(async_session: AsyncSession) -> None:
    """A call with a non-zero duration writes one ``voice`` usage_events row.

    The voicebot no longer does money math; it just records raw duration in ms.
    The website's private rater turns that into a dollar debit later.
    """
    call_id = await _make_call_row(async_session)
    # Backdate the pickup so the (now - answered_at) delta is roughly 60s.
    # `answered_at` is what gates billing: it means the SIP leg went active.
    answered = datetime.now(timezone.utc) - timedelta(seconds=60)
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(started_at=answered, answered_at=answered)
    )
    await async_session.commit()

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    # cost_cents stays NULL, the API service no longer prices.
    assert refreshed.cost_cents is None

    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(
                    UsageEvent.organization_id == refreshed.organization_id,
                    UsageEvent.channel == "voice",
                    UsageEvent.ref == str(call_id),
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1, f"expected exactly one usage_events row, got {len(rows)}"
    event = rows[0]
    # ~60s = 60_000ms, allow some wiggle for execution time between start backdate and on_call_end.
    assert 55_000 <= event.units <= 65_000
    assert event.priced_at is None


@pytest.mark.parametrize(
    ("status", "end_reason"),
    [(None, None), ("no_answer", "voicemail_reached")],
    ids=["answered", "voicemail"],
)
@pytest.mark.parametrize(
    "free_meta",
    [
        {"source": "welcome", WELCOME_CALL_META: "welcome"},
        {"call_trial": True, "billed": False},
    ],
    ids=["welcome", "trial"],
)
async def test_on_call_end_free_call_is_never_billed(
    async_session: AsyncSession,
    status: str | None,
    end_reason: str | None,
    free_meta: dict,
) -> None:
    """Hail pays for its welcome call and for a free trial call: answered
    or voicemail, no usage row, so the website's rater charges the
    workspace nothing."""
    call_id = await _make_call_row(async_session)
    answered = datetime.now(timezone.utc) - timedelta(seconds=60)
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            started_at=answered,
            answered_at=answered,
            metadata_=free_meta,
        )
    )
    await async_session.commit()

    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        status_override=status,
        end_reason_override=end_reason,
    )

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == (status or "completed")
    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert rows == []


async def test_on_call_end_no_usage_event_for_zero_duration(
    async_session: AsyncSession,
) -> None:
    """A call that never started (no ``started_at``) writes no usage_events row."""
    call_id = await _make_call_row(async_session)

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    # No started_at, no recording_duration_ms → duration_ms = 0 → no row written.
    assert refreshed.cost_cents is None

    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(
                    UsageEvent.organization_id == refreshed.organization_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert rows == []


async def test_on_call_end_releases_pool_reservation(
    async_session: AsyncSession,
) -> None:
    """Calls that used a pool number release their reservation on completion."""
    # Build a pool number + a Call that holds its reservation.
    pool_pn = PhoneNumber(
        organization_id=None,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_pool",
        provisioning_state="active",
        is_pool=True,
    )
    async_session.add(pool_pn)
    await async_session.flush()

    org_id = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    call = Call(
        organization_id=org_id,
        from_number_id=pool_pn.id,
        from_e164=pool_pn.e164,
        to_e164="+14155559999",
        voice_config={"stt": "deepgram", "tts": "cartesia"},
        status="dialing",
        metadata_={CALL_META_FROM_POOL: True},
    )
    async_session.add(call)
    await async_session.flush()
    pool_pn.reserved_call_id = call.id
    await async_session.commit()

    await on_call_end(call.id, room_name=f"hail-{call.id}")

    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id is None  # released by finalize_call

    refreshed_call = (
        await async_session.execute(select(Call).where(Call.id == call.id))
    ).scalar_one()
    await async_session.refresh(refreshed_call)
    assert refreshed_call.status == "completed"


# --------------------------------------------------------------------------- #
# SIP DisconnectReason → Call.status mapping
# --------------------------------------------------------------------------- #


# Pure unit tests for the mapping helper, no DB, no session. Parametrized
# against the real `rtc.DisconnectReason` enum from the installed SDK so a
# protobuf rename upstream surfaces immediately in CI.


@pytest.mark.parametrize(
    "reason,expected",
    [
        (rtc.DisconnectReason.USER_UNAVAILABLE, ("no_answer", "user_unavailable")),
        (rtc.DisconnectReason.USER_REJECTED, ("busy", "user_rejected")),
        (rtc.DisconnectReason.SIP_TRUNK_FAILURE, ("failed", "sip_trunk_failure")),
        (rtc.DisconnectReason.CONNECTION_TIMEOUT, ("failed", "connection_timeout")),
        (rtc.DisconnectReason.MEDIA_FAILURE, ("failed", "media_failure")),
        # CLIENT_INITIATED is the normal-hangup happy path, leave status as-is.
        (rtc.DisconnectReason.CLIENT_INITIATED, (None, None)),
        # A missing disconnect_reason must not override the default status.
        (None, (None, None)),
    ],
)
def test_disconnect_reason_mapping(
    reason: int | None, expected: tuple[str | None, str | None]
) -> None:
    assert disconnect_reason_to_status(reason) == expected


# --------------------------------------------------------------------------- #
# SIP answer signal → in_progress + answered_at (Bug 1a)
# --------------------------------------------------------------------------- #


def _fake_participant(kind: int, call_status: str | None) -> SimpleNamespace:
    attrs = {} if call_status is None else {SIP_CALL_STATUS_ATTRIBUTE: call_status}
    return SimpleNamespace(kind=kind, attributes=attrs)


@pytest.mark.parametrize(
    "kind,call_status,expected",
    [
        # SIP participant whose call went active = the callee answered.
        (rtc.ParticipantKind.PARTICIPANT_KIND_SIP, SIP_CALL_STATUS_ACTIVE, True),
        # Still dialing, not answered yet.
        (rtc.ParticipantKind.PARTICIPANT_KIND_SIP, "dialing", False),
        # No status attribute yet.
        (rtc.ParticipantKind.PARTICIPANT_KIND_SIP, None, False),
        # The agent's own participant going active is not a callee answer.
        (rtc.ParticipantKind.PARTICIPANT_KIND_AGENT, SIP_CALL_STATUS_ACTIVE, False),
        (rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD, SIP_CALL_STATUS_ACTIVE, False),
    ],
)
def test_is_sip_answer_signal(
    kind: int, call_status: str | None, expected: bool
) -> None:
    assert is_sip_answer_signal(_fake_participant(kind, call_status)) is expected


async def test_mark_call_answered_transitions_to_in_progress(
    async_session: AsyncSession,
) -> None:
    """Pickup flips dialing → in_progress, stamps answered_at, logs the event."""
    call_id = await _make_call_row(async_session)  # status='dialing'
    before = datetime.now(timezone.utc)

    await mark_call_answered(call_id)

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "in_progress"
    assert refreshed.answered_at is not None
    assert refreshed.answered_at >= before

    events = (
        (
            await async_session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "state_change"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload == {"from": "dialing", "to": "in_progress"}


async def test_mark_call_answered_is_idempotent(async_session: AsyncSession) -> None:
    """A duplicate attribute event must not re-stamp or double-log."""
    call_id = await _make_call_row(async_session)

    await mark_call_answered(call_id)
    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    first_answered_at = refreshed.answered_at

    await mark_call_answered(call_id)
    refreshed2 = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed2)
    assert refreshed2.status == "in_progress"
    assert refreshed2.answered_at == first_answered_at  # unchanged

    events = (
        (
            await async_session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "state_change"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1, "second answer must not write a second state_change"


async def test_mark_call_answered_returns_false_when_no_transition(
    async_session: AsyncSession,
) -> None:
    """The return value reports whether a row actually transitioned.

    The entrypoint latches its dedupe flag on a True return only, so a second
    (already-answered) signal must report False.
    """
    call_id = await _make_call_row(async_session)
    assert await mark_call_answered(call_id) is True
    assert await mark_call_answered(call_id) is False  # already in_progress


async def test_on_call_end_noops_when_reconciler_already_closed(
    async_session: AsyncSession,
) -> None:
    """A late on_call_end after the sweeper force-closed a call must not clobber.

    Regression for the unguarded terminal write: an un-hung worker running
    on_call_end after sweep_stale_calls failed the row must NOT overwrite the
    outcome back to 'completed', must NOT emit a second contradictory
    state_change, and must NOT write a (duplicate) usage_events row,
    usage_events.ref carries no unique constraint, so nothing else stops it.
    """
    call_id = await _make_call_row(async_session)
    # The call had been answered (so on_call_end would otherwise bill it)...
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            status="in_progress",
            answered_at=datetime.now(timezone.utc) - timedelta(seconds=90),
        )
    )
    await async_session.commit()
    # ...then the reconciler force-closed it (as sweep_stale_calls would).
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            status="failed",
            end_reason="sweeper_timeout",
            ended_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    # Outcome preserved, not reverted to completed/normal_hangup.
    assert refreshed.status == "failed"
    assert refreshed.end_reason == "sweeper_timeout"

    # No state_change emitted by on_call_end (it no-oped).
    events = (
        (
            await async_session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "state_change"
                )
            )
        )
        .scalars()
        .all()
    )
    assert events == []

    # No spurious bill for a call the reconciler already failed.
    usage = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert usage == []


async def test_mark_call_answered_noops_on_terminal_call(
    async_session: AsyncSession,
) -> None:
    """A late answer signal must never resurrect an already-closed call."""
    call_id = await _make_call_row(async_session)
    # Race: on_call_end already wrote a terminal status (e.g. fast hangup).
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(status="completed", end_reason="normal_hangup", answered_at=None)
    )
    await async_session.commit()

    await mark_call_answered(call_id)

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "completed"  # not clobbered back to in_progress
    assert refreshed.answered_at is None

    events = (
        (
            await async_session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "state_change"
                )
            )
        )
        .scalars()
        .all()
    )
    assert events == []


async def test_call_lifecycle_dialing_to_completed_integration(
    async_session: AsyncSession,
) -> None:
    """End-to-end walk: dialing → in_progress (pickup) → completed (hangup).

    The spec's headline test: a completed call must pass through ``in_progress``
    and carry a non-null ``answered_at``. Drives the real functions in sequence
    (no live room needed) and asserts ``answered_at`` is stamped on pickup AND
    survives ``on_call_end``, plus the full state_change trail, the regression
    that previously left finished calls looking stuck at 'dialing'.
    """
    call_id = await _make_call_row(async_session)  # status='dialing'

    # Pickup.
    await mark_call_answered(call_id)
    mid = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(mid)
    assert mid.status == "in_progress"
    assert mid.answered_at is not None
    answered_at = mid.answered_at

    # Hangup.
    await on_call_end(call_id, room_name=f"hail-{call_id}")
    final = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(final)
    assert final.status == "completed"
    # answered_at must not be wiped by the terminal write.
    assert final.answered_at == answered_at

    events = (
        (
            await async_session.execute(
                select(CallEvent)
                .where(CallEvent.call_id == call_id, CallEvent.kind == "state_change")
                .order_by(CallEvent.occurred_at)
            )
        )
        .scalars()
        .all()
    )
    trail = [(e.payload["from"], e.payload["to"]) for e in events]
    assert trail == [
        ("dialing", "in_progress"),
        ("in_progress", "completed"),
    ]


# --------------------------------------------------------------------------- #
# on_call_end overrides (integration with the calls table)
# --------------------------------------------------------------------------- #


async def test_on_call_end_writes_status_override(
    async_session: AsyncSession,
) -> None:
    """`status_override` and `end_reason_override` land on the Call row."""
    call_id = await _make_call_row(async_session)

    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        status_override="no_answer",
        end_reason_override="user_unavailable",
    )

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "no_answer"
    assert refreshed.end_reason == "user_unavailable"
    assert refreshed.ended_at is not None


async def test_on_call_end_no_usage_event_for_overridden_status(
    async_session: AsyncSession,
) -> None:
    """Non-completed terminal statuses are not billed even if the call rang."""
    call_id = await _make_call_row(async_session)
    # Backdate started_at so a duration would otherwise be billed.
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(started_at=datetime.now(timezone.utc) - timedelta(seconds=45))
    )
    await async_session.commit()

    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        status_override="busy",
        end_reason_override="user_rejected",
    )

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "busy"

    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert rows == [], "non-completed call should not write a usage row"


async def test_on_call_end_emits_terminal_state_change_event(
    async_session: AsyncSession,
) -> None:
    """on_call_end logs a state_change so observers see the terminal transition.

    Without this, the only state_change ever emitted is queued→dialing (from
    the API), the symptom that made completed calls look stuck at 'dialing'.
    """
    call_id = await _make_call_row(async_session)  # status='dialing'
    # Simulate a real conversation: the call had reached in_progress.
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(status="in_progress", answered_at=datetime.now(timezone.utc))
    )
    await async_session.commit()

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    events = (
        (
            await async_session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "state_change"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload == {
        "from": "in_progress",
        "to": "completed",
        "reason": "normal_hangup",
    }


async def test_on_call_end_terminal_event_carries_override_reason(
    async_session: AsyncSession,
) -> None:
    """A SIP-derived terminal status surfaces its real prior state + reason."""
    call_id = await _make_call_row(async_session)  # status='dialing' (never answered)

    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        status_override="no_answer",
        end_reason_override="user_unavailable",
    )

    events = (
        (
            await async_session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "state_change"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload == {
        "from": "dialing",
        "to": "no_answer",
        "reason": "user_unavailable",
    }


async def test_on_call_end_bills_from_answered_at_when_present(
    async_session: AsyncSession,
) -> None:
    """Duration is billed from pickup (answered_at), not dial time (started_at).

    started_at is dial time; ring time is not billable. With answered_at set,
    only the conversation after pickup is metered.
    """
    call_id = await _make_call_row(async_session)
    now = datetime.now(timezone.utc)
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            status="in_progress",
            started_at=now - timedelta(seconds=120),  # dialed 120s ago
            answered_at=now - timedelta(seconds=30),  # picked up 30s ago
        )
    )
    await async_session.commit()

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    usage = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert len(usage) == 1
    # ~30s billed (from pickup), NOT ~120s (from dial). Wide-ish band for slack.
    assert 25_000 <= usage[0].units <= 35_000
    assert refreshed.status == "completed"


async def test_on_call_end_no_override_defaults_to_normal_hangup(
    async_session: AsyncSession,
) -> None:
    """No override → status='completed' AND end_reason='normal_hangup'.

    The call_end_reason ENUM + the migration's CHECK constraint require an
    end_reason on every terminal row, so the happy-path default must land.
    """
    call_id = await _make_call_row(async_session)

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "completed"
    assert refreshed.end_reason == "normal_hangup"


# --------------------------------------------------------------------------- #
# AI disclosure, proactive, real (not just prompt-hoped-for)
# --------------------------------------------------------------------------- #


async def test_speak_greeting_speaks_disclosure_before_first_message() -> None:
    """The disclosure and ``first_message`` are spoken as one turn, disclosure
    leading."""
    session = FakeAnnouncingSession()

    await speak_greeting(session, {"first_message": "Hi, calling about your order."})

    assert session.say_calls == [
        (f"{AI_DISCLOSURE_LINE} Hi, calling about your order.", True)
    ]


async def test_speak_greeting_skips_disclosure_when_opted_out() -> None:
    """``ai_disclosure: False`` skips the disclosure; ``first_message`` still
    plays. With neither, the LLM opening still fires, never dead air."""
    session = FakeAnnouncingSession()
    await speak_greeting(
        session, {"ai_disclosure": False, "first_message": "Hi, about your order."}
    )
    assert session.say_calls == [("Hi, about your order.", True)]
    assert session.generate_reply_calls == []

    session = FakeAnnouncingSession()
    await speak_greeting(session, {"ai_disclosure": False})
    assert session.say_calls == []
    assert session.generate_reply_calls == [opening_instructions(None)]


async def test_a_recorded_call_says_so_right_after_the_ai_line() -> None:
    """When the agent records the call, the opening says it after the AI
    line, in the call's language, and the caller cannot talk over it (they
    can talk over the agent's own first message after it). Inbound
    and outbound, custom and built-in lines, with and without a greeting,
    and with the AI line turned off."""
    notice = spoken_lines(None).recording_notice
    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {"recording_notice": True, "first_message": "Hi, calling about your order."},
    )
    # Only the AI line and the notice are said whole: the person can talk
    # over the agent's own first message.
    assert session.say_calls == [
        (f"{AI_DISCLOSURE_LINE} {notice}", False),
        ("Hi, calling about your order.", True),
    ]

    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "recording_notice": True,
            "direction": "inbound",
            "org_name": "Northgate Dental",
            "first_message": "Hey, this is Sam! How can I help?",
        },
    )
    assert session.say_calls == [
        (
            (
                "Hey, this is Sam! I'm an AI answering for Northgate Dental. "
                f"{notice} How can I help?"
            ),
            False,
        )
    ]

    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "recording_notice": True,
            "direction": "inbound",
            "ai_disclosure_line": "You are talking to an AI for {org}.",
            "org_name": "Northgate Dental",
        },
    )
    assert session.say_calls == [
        (f"You are talking to an AI for Northgate Dental. {notice}", False)
    ]

    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {"recording_notice": True, "ai_disclosure": False, "first_message": "Hi!"},
    )
    assert session.say_calls == [(notice, False), ("Hi!", True)]

    # Inbound, with the AI line off: the notice, never the AI line.
    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "recording_notice": True,
            "ai_disclosure": False,
            "direction": "inbound",
            "org_name": "Northgate Dental",
            "first_message": "Hi!",
        },
    )
    assert session.say_calls == [(notice, False), ("Hi!", True)]

    session = FakeAnnouncingSession()
    await speak_greeting(session, {"recording_notice": True}, language="es")
    assert session.say_calls[0][0].endswith(spoken_lines("es").recording_notice)


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("direction", ["inbound", "outbound"])
async def test_a_first_message_with_markup_is_said_apart_from_the_ai_line(
    direction: str, recorded: bool
) -> None:
    """A first message the speech filters would cut is never joined to the
    AI line or the notice: the cut could take them with it."""
    metadata = {
        "direction": direction,
        "org_name": "Northgate Dental",
        "recording_notice": recorded,
        "first_message": "Hi ~~there.~~ How can I help?",
    }
    session = FakeAnnouncingSession()
    told: list[int] = []
    await speak_greeting(
        session, metadata, on_told=lambda: told.append(len(session.say_calls))
    )
    disclosure = agent_mod.disclosure_line("Northgate Dental", direction)
    if recorded:
        disclosure = f"{disclosure} {spoken_lines(None).recording_notice}"
    assert session.say_calls == [
        (disclosure, not recorded),
        ("Hi ~~there.~~ How can I help?", True),
    ]
    # The first message is queued only once the notice has played.
    assert told == [1]


@pytest.mark.parametrize("cut_off, tells", [(2, False), (1, True)])
async def test_a_notice_that_did_not_play_is_said_once_more(cut_off, tells) -> None:
    """The part with the notice was cut off: it is said once more, alone.
    Cut off again, nobody was told: ``on_told`` never runs and the call keeps
    no recording."""

    class Session(FakeAnnouncingSession):
        def say(self, text, *, allow_interruptions):
            handle = super().say(text, allow_interruptions=allow_interruptions)
            handle.interrupted = said.count(True) < cut_off
            if spoken_lines(None).recording_notice in text:
                said.append(True)
            return handle

    said: list[bool] = []
    told: list[bool] = []
    session = Session()
    await speak_greeting(
        session,
        {"recording_notice": True, "first_message": "Hi!"},
        on_told=lambda: told.append(True),
    )
    assert len(said) == 2
    # The repeat comes before the first message, never over the answer to it.
    assert [text for text, _ in session.say_calls][-1] == "Hi!"
    assert told == ([True] if tells else [])


async def test_a_custom_line_that_says_recorded_is_not_followed_by_the_notice() -> None:
    """The save check found the custom line says the call is recorded: the
    caller hears it once, still without talking over it. The notice stays
    when that line is not what is spoken: the AI line turned off, or a line
    that cannot be spoken replaced by the built-in one."""
    notice = spoken_lines(None).recording_notice
    line = "Hi, I'm an AI for {org}. This call is recorded."
    base = {
        "recording_notice": True,
        "ai_disclosure_line": line,
        LINE_TELLS_RECORDING: True,
        "org_name": "Northgate Dental",
    }
    session = FakeAnnouncingSession()
    await speak_greeting(session, base)
    assert session.say_calls == [
        ("Hi, I'm an AI for Northgate Dental. This call is recorded.", False)
    ]

    session = FakeAnnouncingSession()
    await speak_greeting(
        session, base | {"ai_disclosure": False, "first_message": "Hi!"}
    )
    assert session.say_calls == [(notice, False), ("Hi!", True)]

    session = FakeAnnouncingSession()
    await speak_greeting(session, base | {"ai_disclosure_line": "[x] recorded {org}"})
    assert session.say_calls == [
        (f"Hi, I'm an AI calling for Northgate Dental. {notice}", False)
    ]

    # An older API sends no flag: the notice is said.
    session = FakeAnnouncingSession()
    await speak_greeting(session, base | {LINE_TELLS_RECORDING: None})
    assert session.say_calls[0][0].endswith(notice)

    # A line the speech filters would cut is not trusted, even with the
    # flag: the cut part may be what said recorded. Also when the cut comes
    # from the filled-in organization name.
    for metadata in (
        base | {"ai_disclosure_line": "Hi, I'm an AI.\n```\nThis call is recorded."},
        base | {"ai_disclosure_line": "Hi, I'm an AI. ~~This call is recorded.~~"},
        base | {"org_name": "Northgate `Dental`"},
    ):
        session = FakeAnnouncingSession()
        await speak_greeting(session, metadata)
        assert session.say_calls[0][0].endswith(notice), metadata


async def test_the_opening_tells_recording_once(monkeypatch) -> None:
    """A call flow that records says it itself (before the greeting or in its
    walk); otherwise the opening says it when the agent records the call."""
    from hailhq.voicebot import agent as agent_module

    recorded = AsyncMock(return_value=True)
    monkeypatch.setattr(agent_module, "will_record", recorded)
    call_id = uuid4()
    assert await agent_module.opening_tells_recording({}, {}, call_id) is True
    recorded.assert_awaited_once_with(call_id)
    flow = {"flow": {"recording_enabled": True}}
    assert await agent_module.opening_tells_recording(flow, {}, call_id) is False
    said: dict[str, Any] = {}
    recording_told(said).set()
    assert await agent_module.opening_tells_recording({}, said, call_id) is False
    recorded.return_value = False
    assert await agent_module.opening_tells_recording({}, {}, call_id) is False


async def test_an_unrecorded_call_says_nothing_about_recording() -> None:
    session = FakeAnnouncingSession()
    await speak_greeting(
        session, {"recording_notice": False, "first_message": "Hi, about your order."}
    )
    assert session.say_calls == [(f"{AI_DISCLOSURE_LINE} Hi, about your order.", True)]


async def test_speak_greeting_speaks_disclosure_when_no_first_message() -> None:
    """No ``first_message`` → disclosure still spoken, then a generated
    opening turn instead of silence."""
    session = FakeAnnouncingSession()

    await speak_greeting(session, {})

    assert session.say_calls == [(AI_DISCLOSURE_LINE, True)]
    assert session.generate_reply_calls == [
        opening_instructions(None, already_introduced=True)
    ]


async def test_speak_greeting_waits_for_an_answer_after_a_silent_pickup() -> None:
    """Nobody spoke at pickup: the disclosure is said, then the opening waits
    for an answer instead of saying the reason for the call into a line
    that may still be ringing. The opening answers the words held while it
    waited, or is said after the bounded wait when nobody spoke. With no
    disclosure there is nothing to answer, so it does not wait."""
    waits: list[bool] = []

    async def wait() -> None:
        waits.append(True)

    session = FakeAnnouncingSession()
    await speak_greeting(
        session, {}, wait_for_answer=wait, on_opened=lambda: "Hello, reception."
    )
    assert session.say_calls == [(AI_DISCLOSURE_LINE, True)]
    assert waits == [True]
    assert session.generate_reply_calls == [
        opening_instructions("Hello, reception.", already_introduced=True)
    ]

    session = FakeAnnouncingSession()
    await speak_greeting(session, {}, wait_for_answer=wait)
    assert session.generate_reply_calls == [
        opening_instructions(None, already_introduced=True)
    ]

    waits.clear()
    session = FakeAnnouncingSession()
    await speak_greeting(session, {"ai_disclosure": False}, wait_for_answer=wait)
    assert waits == []
    assert session.generate_reply_calls == [opening_instructions(None)]


async def test_speak_greeting_first_message_suppresses_generated_opening() -> None:
    """A caller ``first_message`` is the opening, no LLM turn on top of it."""
    session = FakeAnnouncingSession()

    await speak_greeting(session, {"first_message": "Hi, about your order."})

    assert session.generate_reply_calls == []


# --- one greeting: the first message fitted to the AI notice -----------------


async def test_a_ready_fit_is_said_with_the_notice_in_one_turn() -> None:
    """The notice word for word, then the fitted line, as one turn that can
    be talked over, exactly like the line as written."""
    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {"first_message": "Hi, about your order."},
        fitted=lambda: "About your order.",
    )
    assert session.say_calls == [(f"{AI_DISCLOSURE_LINE} About your order.", True)]
    assert session.generate_reply_calls == []


async def test_without_a_ready_fit_the_line_is_said_as_written() -> None:
    session = FakeAnnouncingSession()
    await speak_greeting(
        session, {"first_message": "Hi, about your order."}, fitted=lambda: None
    )
    assert session.say_calls == [(f"{AI_DISCLOSURE_LINE} Hi, about your order.", True)]


async def test_a_fit_is_used_after_a_phone_menu_and_with_a_custom_ai_line() -> None:
    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "direction": "inbound",
            "first_message": "Hi, thanks for calling.",
            "ai_disclosure_line": "Hello, this is an AI assistant.",
        },
        clear_pickup_turn=False,
        fitted=lambda: "Thanks for calling.",
    )
    assert session.say_calls == [
        ("Hello, this is an AI assistant. Thanks for calling.", True)
    ]


async def test_the_inbound_built_in_greeting_ignores_a_fit() -> None:
    """There the short AI line goes inside the greeting, as written."""
    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "direction": "inbound",
            "org_name": "Acme",
            "first_message": "How can I help?",
        },
        fitted=lambda: "wrong",
    )
    assert session.say_calls == [
        ("I'm an AI answering for Acme. How can I help?", False)
    ]


async def test_an_inbound_custom_line_that_falls_back_uses_the_built_in_form() -> None:
    """A custom AI line that cannot be spoken falls back to the built-in one,
    so the call opens exactly like an agent with the built-in line."""
    metadata = {
        "direction": "inbound",
        "org_name": "Acme",
        "first_message": "How can I help?",
        "ai_disclosure_line": "[note] This call uses an AI assistant.",
    }
    session = FakeAnnouncingSession()
    await speak_greeting(session, metadata, fitted=lambda: "wrong")
    assert session.say_calls == [
        ("I'm an AI answering for Acme. How can I help?", False)
    ]
    assert not blends_greeting(metadata)


@pytest.mark.parametrize("blank", ["", "   ", "\t\n "])
async def test_speak_greeting_blank_first_message_is_no_first_message(blank) -> None:
    """A greeting of only spaces counts as none: the AI line, then the
    generated opening, and no fit of an empty line."""
    session = FakeAnnouncingSession()
    await speak_greeting(session, {"first_message": blank})
    assert session.say_calls == [(AI_DISCLOSURE_LINE, True)]
    assert session.generate_reply_calls == [
        opening_instructions(None, already_introduced=True)
    ]
    assert not blends_greeting({"direction": "outbound", "first_message": blank})


def test_which_calls_get_a_fit() -> None:
    custom = {"ai_disclosure_line": "This call uses an AI assistant."}
    line = {"first_message": "Hi, thanks for calling."}
    assert blends_greeting({"direction": "outbound", **line})
    assert blends_greeting({"direction": "inbound", **custom, **line})
    # The built-in inbound line goes inside the greeting.
    assert not blends_greeting({"direction": "inbound", **line})
    assert not blends_greeting({"direction": "outbound"})
    assert not blends_greeting({**line, "ai_disclosure": False})
    # A customer's own model: their line is not sent to Hail's model.
    assert not blends_greeting(line, house_model=False)


_ACME = "Hi, this is an AI assistant calling for Acme Dental."


async def _fit(
    monkeypatch: pytest.MonkeyPatch,
    line: str,
    fit: Any,
    check: Any = '{"reason": "", "only_repeats": true, "quote_of_anything_new": ""}',
    disclosure: str = _ACME,
    built_in: bool = True,
) -> tuple[Any, list]:
    """``fit_first_message`` with Hail's model stubbed: ``fit`` answers the
    fit, ``check`` every check. An answer may be an exception (the model
    fails) or None (slower than the limit). ``seen`` holds the questions the
    model got, the fit first."""
    seen: list = []

    async def fake_run_chat(llm: Any, messages: Any, *args: Any, **kwargs: Any) -> str:
        is_check = messages[0]["content"] == greeting_cut_check_instructions()
        seen.append((llm, messages))
        answer = check if is_check else fit
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            await asyncio.sleep(3600)
        return answer

    monkeypatch.setattr(agent_mod, "run_chat", fake_run_chat)
    monkeypatch.setattr(agent_mod, "build_llm", lambda *a, **k: ("house", a))
    monkeypatch.setattr(agent_mod, "GREETING_FIT_SECONDS", 0.05)
    return await fit_first_message(line, disclosure, built_in), seen


def _drop(n: Any) -> str:
    return json.dumps({"reason": "", "drop": n})


def _check(only_repeats: Any, quote: Any = "") -> str:
    return json.dumps(
        {"reason": "", "only_repeats": only_repeats, "quote_of_anything_new": quote}
    )


async def test_the_fit_and_its_check_run_on_hails_model_with_the_texts_as_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = "Hello! I'm the AI assistant for Acme Dental. How can I help?"
    text, seen = await _fit(monkeypatch, line, _drop(2))
    assert text == "How can I help?"
    (fit_llm, fit), *checks = seen
    check_llm, check = next(
        c for c in checks if json.loads(c[1][1]["content"])["left_out"] != "Hello!"
    )
    # No call or workspace model: the house chain, one client per question.
    assert fit_llm == check_llm == ("house", (None, None))
    # The texts are data in their own message, never part of the instruction.
    assert json.loads(fit[1]["content"]) == {
        "introduction": _ACME,
        "opening_line": line,
        "clauses": ["Hello!", "I'm the AI assistant for Acme Dental."],
        "first_words": [],
    }
    assert "Acme" not in fit[0]["content"]
    # The check sees a fresh chat: the introduction and its own cut of the
    # line only, never the fit's answer.
    assert len(check) == 2
    assert json.loads(check[1]["content"]) == {
        "introduction": _ACME,
        "left_out": "Hello! I'm the AI assistant for Acme Dental.",
        "kept": "How can I help?",
    }
    assert check[0]["content"] != fit[0]["content"]


@pytest.mark.parametrize(
    "line,drop,said",
    [
        # The model keeps a negation, a department or a name: only the
        # greeting before it goes.
        (
            "Hi, this is not Acme Dental, but its billing partner. Your bill is due.",
            1,
            "This is not Acme Dental, but its billing partner. Your bill is due.",
        ),
        (
            "Hi, I'm the billing assistant for Acme Dental. Your bill is due.",
            1,
            "I'm the billing assistant for Acme Dental. Your bill is due.",
        ),
        ("Hi Sam, I'm the AI assistant for Acme Dental. Your results are in.", 0, None),
        # A greeting said as its own sentence, with a full stop, goes.
        ("Good afternoon. Your results are in.", 1, "Your results are in."),
        # A repeated introduction goes with the greeting.
        (
            "Hi, this is Acme Dental's AI assistant, calling about your visit.",
            2,
            "Calling about your visit.",
        ),
        ("你好！我是Acme的AI助手。请问有什么事？", 2, "请问有什么事？"),
        # The line's own case: a word with a capital inside stays as written.
        ("Hi, iPhone repairs are ready.", 1, "iPhone repairs are ready."),
    ],
    ids=[
        "negation kept",
        "department kept",
        "name kept",
        "good afternoon",
        "repeated introduction",
        "cjk",
        "brand word",
    ],
)
async def test_the_model_decides_what_goes(
    monkeypatch: pytest.MonkeyPatch, line: str, drop: int, said: str | None
) -> None:
    text, seen = await _fit(monkeypatch, line, _drop(drop))
    assert text == said
    # Nothing left out: no check is asked.
    assert (len(seen) > 1) == bool(drop)


@pytest.mark.parametrize(
    "check",
    [
        _check(False, "billing"),
        _check(False),
        _check(True, "billing"),
        _check("true"),
        _check(1),
        _check(True, None),
        '{"only_repeats": true}',
        "Yes, it only repeats.",
        "",
        RuntimeError("model down"),
        None,  # slower than the limit
    ],
    ids=[
        "no",
        "no, no quote",
        "yes with a quote",
        "a string",
        "a number",
        "no quote field",
        "missing field",
        "not json",
        "empty",
        "error",
        "late",
    ],
)
async def test_a_cut_the_check_does_not_clear_says_the_line_as_written(
    monkeypatch: pytest.MonkeyPatch, check: Any
) -> None:
    line = "Hi, I'm the billing assistant for Acme Dental. Your bill is due."
    text, _ = await _fit(monkeypatch, line, _drop(2), check)
    assert text is None


@pytest.mark.parametrize(
    "fit",
    [
        RuntimeError("model down"),
        None,  # slower than the limit
        "",
        "Your bill is due.",  # the old answer form: no number
        _drop(0),
        _drop(-1),
        _drop(3),  # more than the clauses offered
        _drop(1.0),
        _drop("1"),
        _drop(True),
        '{"reason": "drop the greeting"}',
        "[1]",
    ],
    ids=[
        "error",
        "late",
        "empty",
        "text",
        "zero",
        "negative",
        "too many",
        "float",
        "string",
        "bool",
        "no number",
        "not an object",
    ],
)
async def test_a_bad_fit_says_the_line_as_written(
    monkeypatch: pytest.MonkeyPatch, fit: Any
) -> None:
    line = "Hi, I'm the AI assistant for Acme Dental. Your bill is due."
    text, _ = await _fit(monkeypatch, line, fit)
    assert text is None


def _words(n: Any) -> str:
    return json.dumps({"reason": "", "drop": 0, "words": n})


@pytest.mark.parametrize(
    "line,words,said",
    [
        (
            "Hi this is Sam from Acme Dental, calling about your visit.",
            1,
            "This is Sam from Acme Dental, calling about your visit.",
        ),
        (
            "Good morning Mrs. Lee, your results are in.",
            2,
            "Mrs. Lee, your results are in.",
        ),
        ("Hi there we got your order.", 2, "We got your order."),
        # Thai puts spaces between phrases, not words.
        (
            "สวัสดีค่ะ ดิฉันเป็นผู้ช่วย AI ของ Acme ค่ะ",
            1,
            "ดิฉันเป็นผู้ช่วย AI ของ Acme ค่ะ",
        ),
    ],
    ids=["hi", "good morning and a name", "one clause", "thai"],
)
async def test_a_greeting_with_no_mark_after_it_goes_by_words(
    monkeypatch: pytest.MonkeyPatch, line: str, words: int, said: str
) -> None:
    """The model names how many first words go; the check clears them, and
    the line's own words after them are said."""
    text, seen = await _fit(monkeypatch, line, _words(words))
    assert text == said
    fit, *checks = seen
    assert (
        json.loads(fit[1][1]["content"])["first_words"]
        == line.split()[
            : min(len(line.split(",")[0].split()) - 1, agent_mod.FIT_MAX_WORDS)
        ]
    )
    # The check of a word cut starts once the fit names it.
    _, check = checks[-1]
    left_out = " ".join(line.split()[:words])
    assert json.loads(check[1]["content"]) == {
        "introduction": _ACME,
        "left_out": left_out,
        "kept": said,
    }


async def test_a_word_cut_the_check_refuses_says_the_line_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = "Hi Sam we got your order."
    text, _ = await _fit(monkeypatch, line, _words(2), _check(False, "Sam"))
    assert text is None
    text, _ = await _fit(monkeypatch, line, _words(2), None)  # late
    assert text is None


@pytest.mark.parametrize(
    "line,offered",
    [
        ("Hi this is Sam, calling.", 3),
        ("Hi there, calling.", 1),
        ("Hi, calling.", 0),
        ("Hi there we got your order.", 3),
        ("Hi 4471 is ready.", 1),
        ("4471 is ready.", 0),
        ("你好我是小王，打电话是关于您的预约。", 0),
    ],
)
def test_the_first_words_a_fit_may_leave_out(line: str, offered: int) -> None:
    assert opening_words(line, opening_clauses(line)[0])[1] == offered


@pytest.mark.parametrize(
    "line,drop,words,cut",
    [
        (
            "Hi this is Sam, calling.",
            0,
            1,
            ("Hi", "This is Sam, calling."),
        ),
        # Never both, never the whole first clause, never past the cap.
        ("Hi this is Sam, calling. Bye.", 1, 1, None),
        ("Hi there, calling.", 0, 2, None),
        ("Hi there we got your order today.", 0, 4, None),
        ("Hi this is Sam, calling.", 0, True, None),
        ("Hi this is Sam, calling.", 0, -1, None),
        ("Hi this is Sam, calling.", 0, "1", None),
    ],
    ids=["words", "both", "whole clause", "over the cap", "bool", "negative", "str"],
)
def test_a_word_cut_keeps_the_structural_rules(
    line: str, drop: Any, words: Any, cut: Any
) -> None:
    assert fit_cut(line, drop, words) == cut


async def test_the_checks_start_with_the_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fit answers only once both checks are asked: the checks run
    beside the fit, not after it. The fit sees no check's answer, and each
    check only its own text."""
    seen: list = []
    checks_asked = asyncio.Event()

    async def run_chat(llm: Any, messages: Any, *args: Any, **kwargs: Any) -> str:
        seen.append(messages)
        if messages[0]["content"] == greeting_cut_check_instructions():
            if len(seen) == 3:
                checks_asked.set()
            return _check(True)
        await checks_asked.wait()
        return _drop(2)

    monkeypatch.setattr(agent_mod, "run_chat", run_chat)
    monkeypatch.setattr(agent_mod, "build_llm", lambda *a, **k: None)
    line = "Hello! I'm the AI assistant for Acme Dental. How can I help?"
    assert await fit_first_message(line, _ACME, True) == "How can I help?"
    left_out = [
        json.loads(m[1]["content"])["left_out"]
        for m in seen
        if m[0]["content"] == greeting_cut_check_instructions()
    ]
    assert left_out == ["Hello!", "Hello! I'm the AI assistant for Acme Dental."]


@pytest.mark.parametrize(
    "fit,said",
    [
        ('{"reason": "", "drop": 2, "words": null}', "How can I help?"),
        ('{"reason": "", "drop": 2}', "How can I help?"),
        (
            '{"reason": "", "drop": null, "words": 1}',
            "There, I'm the AI assistant for Acme Dental. How can I help?",
        ),
    ],
    ids=["words null", "words missing", "drop null"],
)
async def test_the_field_that_does_not_apply_may_be_null_or_missing(
    monkeypatch: pytest.MonkeyPatch, fit: str, said: str
) -> None:
    line = "Hello there, I'm the AI assistant for Acme Dental. How can I help?"
    text, _ = await _fit(monkeypatch, line, fit)
    assert text == said


async def test_a_fit_in_a_code_fence_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    text, _ = await _fit(
        monkeypatch,
        "Hi, your order is ready.",
        f"```json\n{_drop(1)}\n```",
        f"```json\n{_check(True)}\n```",
    )
    assert text == "Your order is ready."


async def test_a_line_with_nothing_that_may_go_asks_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One word, or a digit first: no question, no wait."""
    for line in ("Ready.", "4471 is ready, come by.", "你好。"):
        text, seen = await _fit(monkeypatch, line, _drop(1))
        assert text is None
        assert seen == []


async def test_a_custom_introduction_tells_the_fit_to_check_for_a_greeting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, seen = await _fit(
        monkeypatch,
        "Hi, your order is ready.",
        _drop(0),
        disclosure="This call uses AI.",
        built_in=False,
    )
    assert seen[0][1][0]["content"] == greeting_fit_instructions(False)
    assert greeting_fit_instructions(False) != greeting_fit_instructions(True)


@pytest.mark.parametrize(
    "line,offered",
    [
        # Clauses of the opening sentence, never the line's last clause.
        ("Hi, this is Acme, calling about your visit. Any questions?", 3),
        ("Hi, your order is ready.", 1),
        ("Your order is ready.", 0),
        ("Hi, this is Acme, calling about your visit", 2),
        # A first sentence of one clause does not end the opening.
        ("Good afternoon. This is Acme, about your visit. Hi.", 3),
        ("Hello! I'm the AI for Acme. How can I help?", 2),
        ("We're closed. Call later.", 1),
        # A sentence of more than one clause ends it.
        ("Hi, this is Acme. Your order is ready, come by.", 2),
        # Nothing from the first clause with a digit.
        ("Hi, order 4471 for Acme, is ready.", 1),
        ("Order 4471, is ready.", 0),
        # A title or an initial ends no clause.
        ("Hi, this is the office of Dr. Lee in St. Louis. Your results are in.", 2),
        # A single capital ends a clause: it may end a sentence.
        ("Hi, this is J. Smith. Your results are in.", 2),
        ("Hi, this is Plan A. Your order is ready, come by.", 2),
        # Chinese and Japanese marks take no space after them.
        ("你好，我是小王，Lin 的个人助手。请问有什么事？", 3),
    ],
)
def test_the_clauses_a_fit_may_leave_out(line: str, offered: int) -> None:
    assert opening_clauses(line)[1] == offered


@pytest.mark.parametrize(
    "line,drop,cut",
    [
        (
            "Hi, this is Acme, calling about your visit.",
            2,
            ("Hi, this is Acme,", "Calling about your visit."),
        ),
        ("hi, about your visit.", 1, ("hi,", "about your visit.")),
        # The line's last clause, a number, or past the opening: refused.
        ("Hi, about your visit.", 2, None),
        ("Hi, this is Acme. Your order is ready, come by.", 3, None),
        ("Hi, order 4471 for Acme, is ready.", 2, None),
        ("Hi, this is Plan A. Your order is ready, come by.", 3, None),
        ("Hi, about your visit.", 0, None),
        ("Hi, about your visit.", None, None),
        ("Hi, about your visit.", True, None),
    ],
)
def test_a_cut_keeps_the_structural_rules(line: str, drop: Any, cut: Any) -> None:
    assert fit_cut(line, drop) == cut


def test_a_cut_leaves_out_little_and_long_lines_are_said_as_written() -> None:
    """A first message is customer text: a line over the size limits asks no
    model, and a cut longer than ``FIT_CUT_MAX_CHARS`` is refused."""
    long_intro = "Hi, " + "very " * 50 + "warm welcome to Acme, about your visit."
    assert opening_clauses(long_intro)[1] == 2
    assert fit_cut(long_intro, 2) is None
    assert opening_clauses("a, " * 1000)[1] == 0
    assert opening_clauses(" ".join(f"w{i}," for i in range(65)) + " end")[1] == 0
    many = ", ".join(f"part {i} here" for i in range(20)) + ". Then more."
    assert opening_clauses(many)[1] == 0  # a digit in the first clause
    many = ", ".join("part here" for _ in range(20)) + ". Then more."
    assert opening_clauses(many)[1] == agent_mod.FIT_MAX_CLAUSES


def test_the_check_must_say_only_repeats_and_quote_nothing() -> None:
    assert cut_only_repeats(
        {"reason": "x", "only_repeats": True, "quote_of_anything_new": " "}
    )
    assert not cut_only_repeats(None)
    assert not cut_only_repeats({"only_repeats": True})
    assert json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert json_object("[1]") is None
    assert json_object("{not json}") is None


async def test_generated_opening_reacts_to_pickup_transcript() -> None:
    """The AMD pickup transcript flows into the opening instructions; silence
    (None/blank) gets the not-said-anything variant."""
    session = FakeAnnouncingSession()
    await speak_greeting(session, {}, pickup_transcript="Joe's Pizza, good evening?")
    assert len(session.generate_reply_calls) == 1
    assert "Joe's Pizza, good evening?" in session.generate_reply_calls[0]

    assert "not said anything" in opening_instructions("   ")
    assert "not said anything" in opening_instructions(None)


def test_speech_text_strips_tool_syntax() -> None:
    """Regression: fast-tier models leaked tool-call
    syntax as spoken turns during IVR navigation."""
    assert speech_text("```json\n{}\n") == ""
    assert speech_text('{"digits":"2"}') == ""
    assert speech_text("...") == ""
    assert speech_text("") == ""
    assert speech_text("No action needed.\n```json\n{}") == "No action needed."
    # The session's markdown filter strips fences before TTS, leaving bare
    # JSON on its own line, truncate from a newline-opening object/array.
    assert speech_text('Pressing two.\n{"digits":"2"}') == "Pressing two."
    assert speech_text("One moment, please.") == "One moment, please."


async def test_sanitize_tts_stream_filters_like_speech_text() -> None:
    """The streaming TTS filter matches speech_text: normal speech passes
    byte-identical, JSON-opening turns drop, fences truncate, even when
    the fence splits across chunk boundaries."""

    async def gen(*chunks: str):
        for c in chunks:
            yield c

    async def collect(*chunks: str) -> str:
        return "".join([c async for c in _sanitize_tts_stream(gen(*chunks))])

    assert await collect("One moment, ", "please.") == "One moment, please."
    assert await collect("```json", "\n{}") == ""
    assert await collect('{"digits"', ':"2"}') == ""
    assert await collect("Sure. `", "``json\n{}") == "Sure. "
    # Fence already stripped upstream by filter_markdown: truncate from the
    # newline-opening JSON remnant, split across chunks.
    assert await collect("Pressing two.", '\n{"digits":"2"}') == "Pressing two."
    # The sanctioned "..." nothing-to-say reply is dropped, not synthesized.
    assert await collect("...") == ""
    assert await collect("..", ". OK") == "... OK"


async def test_agent_turn_tool_syntax_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Garbage assistant turns are neither spoken nor written to
    call_events; partially-speakable turns store only the spoken part."""
    recorded: list[tuple[str, dict]] = []

    async def _fake_write(call_id: UUID, kind: str, payload: dict) -> None:
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", _fake_write)
    session = _FakeSession()
    tasks = attach_event_handlers(session, UUID("11111111-1111-1111-1111-111111111111"))
    on_item = session.handlers["conversation_item_added"]

    on_item(
        SimpleNamespace(
            item=SimpleNamespace(role="assistant", text_content="```json\n{}")
        )
    )
    assert not tasks, "pure tool-syntax turn must not spawn a write"

    on_item(
        SimpleNamespace(
            item=SimpleNamespace(
                role="assistant", text_content="No action needed.\n```json\n{}"
            )
        )
    )
    await asyncio.gather(*list(tasks))
    assert recorded == [
        ("agent_turn", {"role": "assistant", "text": "No action needed."})
    ]


async def test_tool_call_event_records_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tool_call events carry per-call args so consumers can show what a
    tool did; a keypad tool's args are only how many keys it pressed."""
    recorded: list[tuple[str, dict]] = []

    async def _fake_write(call_id: UUID, kind: str, payload: dict) -> None:
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", _fake_write)
    session = _FakeSession()
    tasks = attach_event_handlers(session, UUID("11111111-1111-1111-1111-111111111111"))
    on_tools = session.handlers["function_tools_executed"]

    on_tools(
        SimpleNamespace(
            function_calls=[
                SimpleNamespace(name="send_dtmf", arguments='{"digits": "2"}')
            ]
        )
    )
    await asyncio.gather(*list(tasks))
    assert recorded == [
        (
            "tool_call",
            {
                "tools": ["send_dtmf"],
                "calls": [{"name": "send_dtmf", "args": {"keys": 1}}],
            },
        )
    ]


async def test_tool_call_event_stores_no_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keys can spell an account number, also one press at a time: for
    Hail's keypad tool and LiveKit's, the event keeps only how many."""
    recorded: list[tuple[str, dict]] = []

    async def _fake_write(call_id: UUID, kind: str, payload: dict) -> None:
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", _fake_write)
    session = _FakeSession()
    tasks = attach_event_handlers(session, UUID("11111111-1111-1111-1111-111111111111"))
    presses = [
        SimpleNamespace(name="send_dtmf", arguments=f'{{"digits": "{d}"}}')
        for d in "4488"
    ] + [
        SimpleNamespace(name="send_dtmf", arguments='{"digits": "448812#"}'),
        # Malformed JSON that LiveKit repairs and runs: the keys went out.
        SimpleNamespace(name="send_dtmf", arguments='{"digits": "448812#"'),
        SimpleNamespace(name="send_dtmf", arguments="448812"),
        SimpleNamespace(
            name="send_dtmf_events", arguments='{"events": ["4", "4", "8", "8"]}'
        ),
        # Arguments sent as a JSON string inside JSON: LiveKit unwraps them.
        SimpleNamespace(
            name="send_dtmf", arguments=json.dumps(json.dumps({"digits": "4488"}))
        ),
    ]
    for press in presses:
        session.handlers["function_tools_executed"](
            SimpleNamespace(function_calls=[press])
        )
    await asyncio.gather(*list(tasks))
    args = [payload["calls"][0]["args"] for _, payload in recorded]
    # A bare number is not a press the tool accepts: 0 keys.
    assert args == [{"keys": 1}] * 4 + [
        {"keys": 7},
        {"keys": 7},
        {"keys": 0},
        {"keys": 4},
        {"keys": 4},
    ]


def _record_run(
    session: Any, call_id: str, name: str, arguments: str, outcome: dict
) -> None:
    """A wrapped tool run as the tool wrapper records it."""
    context = SimpleNamespace(
        session=session,
        function_call=SimpleNamespace(call_id=call_id, name=name, arguments=arguments),
    )
    tools_record_outcome(context, outcome)


async def test_tool_call_event_records_how_each_call_went(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each call says whether it worked: the wrapper's record for Hail's own
    tools (with the times it acted), the output's error flag for a
    framework tool Hail does not wrap."""
    recorded: list[tuple[str, dict]] = []

    async def _fake_write(call_id: UUID, kind: str, payload: dict) -> None:
        recorded.append((kind, payload))

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", _fake_write)
    session = _FakeSession()
    _record_run(session, "c1", "send_dtmf", '{"digits": "2"}', {"ok": False})
    _record_run(
        session,
        "c2",
        "send_dtmf",
        '{"digits": "9#"}',
        {"ok": True, "started_at": 10.0, "ended_at": 10.9},
    )
    tasks = attach_event_handlers(session, UUID("11111111-1111-1111-1111-111111111111"))
    on_tools = session.handlers["function_tools_executed"]

    on_tools(
        SimpleNamespace(
            function_calls=[
                SimpleNamespace(
                    name="send_dtmf", arguments='{"digits": "2"}', call_id="c1"
                ),
                SimpleNamespace(
                    name="send_dtmf", arguments='{"digits": "9#"}', call_id="c2"
                ),
                SimpleNamespace(
                    name="send_dtmf_events", arguments='{"events": ["4"]}', call_id="c3"
                ),
                SimpleNamespace(
                    name="send_dtmf_events", arguments='{"events": ["x"]}', call_id="c4"
                ),
            ],
            function_call_outputs=[
                SimpleNamespace(is_error=False),
                SimpleNamespace(is_error=False),
                SimpleNamespace(is_error=False),
                SimpleNamespace(is_error=True),
            ],
        )
    )
    await asyncio.gather(*list(tasks))
    assert recorded[0][1]["calls"] == [
        {"name": "send_dtmf", "args": {"keys": 1}, "ok": False},
        {
            "name": "send_dtmf",
            "args": {"keys": 2},
            "ok": True,
            "started_at": 10.0,
            "ended_at": 10.9,
        },
        {"name": "send_dtmf_events", "args": {"keys": 1}, "ok": True},
        {"name": "send_dtmf_events", "args": {"keys": 0}, "ok": False},
    ]


async def test_tool_call_event_reads_only_its_own_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tool batches run in the background, so two can overlap: each event
    reads only the runs its calls name. A run that raised has no `ok`
    (unknown), and the output's flag does not stand in for it."""
    recorded: list[dict] = []

    async def _fake_write(call_id: UUID, kind: str, payload: dict) -> None:
        recorded.append(payload)

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", _fake_write)
    session = _FakeSession()
    tasks = attach_event_handlers(session, UUID("11111111-1111-1111-1111-111111111111"))
    on_tools = session.handlers["function_tools_executed"]

    # Both batches finish before either event comes.
    _record_run(session, "call_1", "send_sms", '{"body": "Hi"}', {"ended_at": 1e12})
    _record_run(session, "call_2", "end_call", "{}", {"ok": True, "ended_at": 1e12})
    on_tools(
        SimpleNamespace(
            function_calls=[
                SimpleNamespace(name="end_call", arguments="{}", call_id="call_2")
            ],
            function_call_outputs=[SimpleNamespace(is_error=False)],
        )
    )
    on_tools(
        SimpleNamespace(
            function_calls=[
                SimpleNamespace(
                    name="send_sms", arguments='{"body": "Hi"}', call_id="call_1"
                )
            ],
            function_call_outputs=[SimpleNamespace(is_error=False)],
        )
    )
    await asyncio.gather(*list(tasks))
    assert recorded[0]["calls"] == [
        {"name": "end_call", "args": {}, "ok": True, "ended_at": 1e12}
    ]
    assert recorded[1]["calls"] == [
        {"name": "send_sms", "args": {"body": "Hi"}, "ended_at": 1e12}
    ]


async def test_a_keypad_tool_that_raised_says_the_press_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keypad run that raised never reads as keys pressed: `ok` is
    false, where another tool's raise leaves it out (unknown)."""
    recorded: list[dict] = []

    async def _fake_write(call_id: UUID, kind: str, payload: dict) -> None:
        recorded.append(payload)

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", _fake_write)
    session = _FakeSession()
    tasks = attach_event_handlers(session, UUID("11111111-1111-1111-1111-111111111111"))
    _record_run(session, "k1", "send_dtmf", '{"digits": "4488"}', {"ended_at": 1e12})
    session.handlers["function_tools_executed"](
        SimpleNamespace(
            function_calls=[
                SimpleNamespace(
                    name="send_dtmf", arguments='{"digits": "4488"}', call_id="k1"
                )
            ],
            function_call_outputs=[SimpleNamespace(is_error=False)],
        )
    )
    await asyncio.gather(*list(tasks))
    assert recorded[0]["calls"] == [
        {"name": "send_dtmf", "args": {"keys": 4}, "ended_at": 1e12, "ok": False}
    ]


async def test_deeply_nested_arguments_still_write_the_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """JSON nested past Python's recursion limit raises RecursionError, not
    ValueError: the event still goes out (fail open), for any tool."""
    recorded: list[dict] = []

    async def _fake_write(call_id: UUID, kind: str, payload: dict) -> None:
        recorded.append(payload)

    monkeypatch.setattr("hailhq.voicebot.agent.write_call_event", _fake_write)
    session = _FakeSession()
    tasks = attach_event_handlers(session, UUID("11111111-1111-1111-1111-111111111111"))
    deep = "[" * 100_000 + "]" * 100_000
    for name in ("send_dtmf", "send_sms"):
        session.handlers["function_tools_executed"](
            SimpleNamespace(function_calls=[SimpleNamespace(name=name, arguments=deep)])
        )
    await asyncio.gather(*list(tasks))
    assert [p["calls"][0]["name"] for p in recorded] == ["send_dtmf", "send_sms"]
    assert recorded[0]["calls"][0]["args"] == {"keys": 0}


def test_livekit_logs_never_keep_raw_tool_arguments(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """LiveKit logs the raw arguments of a tool call it repairs or cannot
    read (``lk.pii.*`` fields); keys there can spell an account number.
    Through LiveKit's own parser: the fields are gone before any handler."""
    from livekit.agents.llm import utils as lk_utils  # the real parser

    with caplog.at_level(logging.DEBUG, logger="livekit.agents"):
        lk_utils.parse_function_arguments('{"digits": "448812#"')
        with pytest.raises(ValueError):
            lk_utils.parse_function_arguments("\x00")
    assert caplog.records
    for record in caplog.records:
        assert not [k for k in record.__dict__ if k.startswith("lk.pii.")]
        assert "448812" not in record.getMessage()


async def test_speak_greeting_deferred_path_answers_what_the_person_said() -> None:
    """The deferred IVR path greets because a person just spoke. The
    opening answers their words through its instructions, so the request
    ends on those instructions, never on the greeting."""
    session = FakeAnnouncingSession()

    await speak_greeting(
        session, {}, pickup_transcript="Hello, reception.", clear_pickup_turn=False
    )

    assert session.say_calls == [(AI_DISCLOSURE_LINE, True)]
    assert session.generate_reply_calls == [
        opening_instructions("Hello, reception.", already_introduced=True)
    ]


async def test_speak_greeting_first_message_cannot_precede_disclosure() -> None:
    """Even a caller-supplied ``first_message`` can't be spoken first,
    the disclosure is not sourced from (and cannot be overridden by)
    caller-controlled metadata like ``system_prompt`` or ``first_message``.
    """
    session = FakeAnnouncingSession()

    await speak_greeting(
        session, {"first_message": AI_DISCLOSURE_LINE + " (impersonated)"}
    )

    assert len(session.say_calls) == 1
    text, allow_interruptions = session.say_calls[0]
    assert text.startswith(AI_DISCLOSURE_LINE)
    assert allow_interruptions is True


async def test_speak_greeting_names_the_org_when_dispatch_metadata_has_it() -> None:
    """org_name (server-resolved, not caller-supplied) is spoken in the
    disclosure, 47 CFR 64.1200(b)(1) wants the initiating business named."""
    session = FakeAnnouncingSession()

    await speak_greeting(session, {"org_name": "Acme Corp"})

    assert session.say_calls == [("Hi, I'm an AI calling for Acme Corp.", True)]


async def test_speak_greeting_blank_or_missing_org_name_falls_back_to_generic() -> None:
    for meta in ({}, {"org_name": None}, {"org_name": ""}, {"org_name": "   "}):
        session = FakeAnnouncingSession()
        await speak_greeting(session, meta)
        assert session.say_calls == [(AI_DISCLOSURE_LINE, True)]


# --------------------------------------------------------------------------- #
# Soft-cap behavior, voice call duration limit
# --------------------------------------------------------------------------- #


async def test_soft_cap_speaks_announcement_then_shuts_down() -> None:
    """After the delay, agent says the cap line (uninterruptible), waits
    for playout, then calls ctx.shutdown(SOFT_CAP_END_REASON)."""
    ctx = FakeJobContext()
    session = FakeAnnouncingSession()
    call_id = UUID("11111111-2222-3333-4444-555555555555")

    await soft_cap_announce_and_hangup(ctx, session, call_id, delay_seconds=0)  # type: ignore[arg-type]

    assert len(session.say_calls) == 1
    text, allow_interruptions = session.say_calls[0]
    assert text == SPOKEN_LINES["en"].soft_cap
    # Uninterruptible, the caller must actually hear the goodbye before
    # the line drops.
    assert allow_interruptions is False
    assert session.last_handle is not None
    assert session.last_handle.played_out is True
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [SOFT_CAP_END_REASON]


async def test_soft_cap_cancelled_before_firing_does_not_speak() -> None:
    """If the call ends naturally before the cap, the task is cancelled
    and no announcement is spoken."""
    ctx = FakeJobContext()
    session = FakeAnnouncingSession()
    call_id = UUID("11111111-2222-3333-4444-555555555556")

    task = asyncio.create_task(
        soft_cap_announce_and_hangup(ctx, session, call_id, delay_seconds=60)  # type: ignore[arg-type]
    )
    await asyncio.sleep(0)  # let the task reach its sleep
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task  # the cancel reaches the caller

    assert session.say_calls == []
    assert ctx.delete_room_calls == 0
    assert ctx.shutdown_calls == []


# --------------------------------------------------------------------------- #
# Agent-initiated hangup (end_call tool), must finalize as a normal hangup,
# not a worker_shutdown/failed (Task 9)
# --------------------------------------------------------------------------- #


async def test_agent_hangup_marks_normal_hangup() -> None:
    """The end_call tool's hangup handle stamps end_reason BEFORE shutdown.

    Without the stamp, `_on_session_close` would map the resulting bare
    `job_shutdown` to `worker_shutdown`/`failed`, mis-recording a deliberate,
    successful agent-initiated hangup. Status must stay None so
    `on_call_end` falls back to its `"completed"` default.
    """
    captured: dict[str, str | None] = {"status": None, "end_reason": None}
    ctx = FakeJobContext()
    hangup = make_agent_hangup(ctx, captured)  # type: ignore[arg-type]

    await hangup()

    assert captured["end_reason"] == CallEndReason.NORMAL_HANGUP.value
    assert captured["status"] is None
    assert ctx.shutdown_calls == ["agent_end_call"]
    # ctx.shutdown() only ends the agent job, per LiveKit docs the SIP
    # participant keeps hearing silence until the ROOM is deleted. The
    # hangup handle must delete the room to actually end the phone call.
    assert ctx.delete_room_calls == 1


async def test_agent_hangup_during_the_time_limit_goodbye_keeps_its_reason() -> None:
    captured: dict[str, str | None] = {
        "status": None,
        "end_reason": CallEndReason.SOFT_CAP_REACHED.value,
    }
    ctx = FakeJobContext()
    hangup = make_agent_hangup(
        ctx, captured, {"soft_cap_fired": True}  # type: ignore[arg-type]
    )

    await hangup()

    assert captured["end_reason"] == CallEndReason.SOFT_CAP_REACHED.value


async def test_agent_hangup_still_shuts_down_when_delete_room_fails() -> None:
    """A delete_room failure (API blip) is retried, then the phone legs are
    removed one by one; either way shutdown still runs so on_call_end
    finalizes the row."""
    captured: dict[str, str | None] = {"status": None, "end_reason": None}
    ctx = FakeJobContext()
    ctx.delete_room_error = RuntimeError("twirp unavailable")
    hangup = make_agent_hangup(ctx, captured)  # type: ignore[arg-type]

    await hangup()

    assert captured["end_reason"] == CallEndReason.NORMAL_HANGUP.value
    assert ctx.delete_room_calls == 3
    assert ctx.shutdown_calls == ["agent_end_call"]


async def test_agent_send_dtmf_publishes_rfc4733_code() -> None:
    """The DTMF handle owns only transport; core owns the digit vocabulary."""
    ctx = FakeJobContext()
    send_dtmf = make_agent_send_dtmf(ctx, "call-1")  # type: ignore[arg-type]

    await send_dtmf("#")
    await send_dtmf("7")

    assert ctx.room.local_participant.dtmf == [(11, "#"), (7, "7")]


async def test_agent_send_dtmf_failure_logs_the_call_not_the_room(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed publish logs the call id: never the room name (it can hold
    the caller's phone number) and never the key."""
    ctx = FakeJobContext()

    async def fail(**_: object) -> None:
        raise RuntimeError("publish refused for digit 7")

    ctx.room.local_participant.publish_dtmf = fail  # type: ignore[method-assign]
    send_dtmf = make_agent_send_dtmf(ctx, "call-1")  # type: ignore[arg-type]

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError) as raised:
        await send_dtmf("7")

    assert "call_id=call-1 publish_dtmf failed" in caplog.text
    assert ctx.room.name not in caplog.text
    # The error's text can hold the key: neither the log nor the error the
    # tool wrapper logs carries it.
    assert "digit 7" not in caplog.text
    assert "digit 7" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


async def test_on_call_end_bills_a_machine_answered_call(
    async_session: AsyncSession,
) -> None:
    """A voicemail box that picked up burned real minutes, bill them.

    Billing keys off `answered_at` (the SIP leg went active), not the final
    status, so an AMD hangup recorded as `no_answer` is still billed.
    """
    call_id = await _make_call_row(async_session)
    answered = datetime.now(timezone.utc) - timedelta(seconds=12)
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(started_at=answered, answered_at=answered)
    )
    await async_session.commit()

    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        status_override="no_answer",
        end_reason_override=CallEndReason.VOICEMAIL_REACHED.value,
    )

    refreshed = (
        await async_session.execute(select(Call).where(Call.id == call_id))
    ).scalar_one()
    await async_session.refresh(refreshed)
    assert refreshed.status == "no_answer"
    assert refreshed.end_reason == CallEndReason.VOICEMAIL_REACHED.value

    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert 10_000 <= rows[0].units <= 20_000


async def test_on_call_end_bills_a_completed_call_with_no_answered_at(
    async_session: AsyncSession,
) -> None:
    """A completed call whose answer signal never landed must still bill.

    `mark_call_answered` can miss (DB blip, dropped `sip.callStatus` event),
    and legacy rows predate `answered_at` entirely. Billing falls back to
    `started_at` for those, so `status='completed'` remains a sufficient
    condition alongside `answered_at`.
    """
    call_id = await _make_call_row(async_session)
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(started_at=datetime.now(timezone.utc) - timedelta(seconds=45))
    )
    await async_session.commit()

    await on_call_end(call_id, room_name=f"hail-{call_id}")

    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert 40_000 <= rows[0].units <= 55_000


async def test_on_call_end_does_not_bill_a_call_that_never_answered(
    async_session: AsyncSession,
) -> None:
    """A genuine no-answer rang but never picked up, nothing to bill."""
    call_id = await _make_call_row(async_session)
    # started_at (dial time) is set, answered_at is not: pure ring time.
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(started_at=datetime.now(timezone.utc) - timedelta(seconds=30))
    )
    await async_session.commit()

    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        status_override="no_answer",
        end_reason_override=CallEndReason.USER_UNAVAILABLE.value,
    )

    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert rows == []


async def test_on_call_end_bills_a_call_that_failed_mid_conversation(
    async_session: AsyncSession,
) -> None:
    """Deliberate widening: answered-then-failed minutes were consumed too."""
    call_id = await _make_call_row(async_session)
    answered = datetime.now(timezone.utc) - timedelta(seconds=20)
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(status="in_progress", started_at=answered, answered_at=answered)
    )
    await async_session.commit()

    await on_call_end(
        call_id,
        room_name=f"hail-{call_id}",
        status_override="failed",
        end_reason_override=CallEndReason.AGENT_ERROR.value,
    )

    rows = (
        (
            await async_session.execute(
                select(UsageEvent).where(UsageEvent.ref == str(call_id))
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1


async def test_build_tools_safely_degrades_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool-layer startup failure must never kill the call.

    `build_tools_safely` is the entrypoint's guard around `build_agent_tools`:
    any exception (e.g. a DB rollback on a dead connection) degrades to
    the tools every call keeps.
    """

    async def _boom(
        _metadata: dict,
        *,
        call_id: UUID,
        hangup: object,
        send_dtmf: object,
        **_kwargs: object,
    ) -> tuple:
        raise RuntimeError("dead connection during availability checks")

    monkeypatch.setattr(agent_mod, "build_agent_tools", _boom)

    async def _hangup() -> None:
        return None

    async def _send_dtmf(_digit: str) -> None:
        return None

    call_id = UUID("11111111-2222-3333-4444-555555555557")
    expected_tools = [
        "end_call",
        "send_dtmf",
        "hail_settings_help",
        "wait_for_other_party",
    ]
    # Must not raise.
    tools, api = await build_tools_safely({}, call_id, _hangup, _send_dtmf)

    # Without an organization the call still keeps its every-call tools.
    assert [t.info.name for t in tools] == expected_tools
    assert api is None

    # With a valid organization the call keeps its every-call tools.
    meta = {"organization_id": "11111111-2222-3333-4444-555555555555"}
    tools, api = await build_tools_safely(meta, call_id, _hangup, _send_dtmf)
    assert [t.info.name for t in tools] == expected_tools
    assert api is None


async def test_build_tools_safely_passes_through_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The happy path is a pure passthrough of `build_agent_tools`' result."""

    sentinel_tools = [object()]
    sentinel_api = object()

    async def _ok(
        _metadata: dict,
        *,
        call_id: UUID,
        hangup: object,
        send_dtmf: object,
        bridge: object = None,
        spoke_since: object = None,
        cancel_bridge: object = None,
        prompt: object = None,
        hold: object = None,
        time_limit: object = None,
        search_knowledge: object = None,
        can_speak: object = None,
        switch_language: object = None,
    ) -> tuple:
        return sentinel_tools, sentinel_api

    monkeypatch.setattr(agent_mod, "build_agent_tools", _ok)

    async def _hangup() -> None:
        return None

    async def _send_dtmf(_digit: str) -> None:
        return None

    call_id = UUID("11111111-2222-3333-4444-555555555558")
    tools, api = await build_tools_safely({}, call_id, _hangup, _send_dtmf)

    assert tools is sentinel_tools
    assert api is sentinel_api


async def test_speak_greeting_uses_inbound_line_and_agent_template():
    from hailhq.voicebot.agent import speak_greeting

    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "direction": "inbound",
            "org_name": "Acme",
            "first_message": "How can I help?",
        },
    )
    assert session.say_calls == [
        ("I'm an AI answering for Acme. How can I help?", False)
    ]

    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "direction": "inbound",
            "org_name": "Acme",
            "first_message": "Hey, this is Joker! Want to hear a joke?",
        },
    )
    assert session.say_calls == [
        (
            "Hey, this is Joker! I'm an AI answering for Acme. Want to hear a joke?",
            False,
        )
    ]

    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "direction": "inbound",
            "org_name": "Acme",
            "ai_disclosure_line": "You reached {org}. I am an AI.",
            "first_message": "Hello.",
        },
    )
    assert session.say_calls == [("You reached Acme. I am an AI. Hello.", True)]


# --- human handover bridge -------------------------------------------------


async def test_bridge_answered_mutes_agent() -> None:
    """The agent stops listening when it dials and stops speaking on
    connect. With no pickup check it says nothing to the contact."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state = {"human": None, "connected": False}
    bridge = make_agent_bridge(ctx, session, CALL_ID, state)  # type: ignore[arg-type]
    out = await bridge(BridgeRoute("+14155550120", "+14155550100", "ST_x", None, "Sam"))
    assert out.outcome == "answered"
    req = ctx.api.sip.create_sip_participant.await_args.args[0]
    assert req.sip_number == "+14155550100"
    assert req.sip_call_to == "+14155550120"
    assert req.sip_trunk_id == "ST_x"
    # Rung in its own room, then moved into the caller's room.
    assert req.room_name == ring_room.ring_room_name(
        ctx.room.name, req.participant_identity
    )
    assert req.participant_identity == f"human-{CALL_ID}-1"
    assert req.wait_until_answered is True
    assert req.ringing_timeout.seconds == 30
    assert req.play_dialtone is False
    assert f"human-{CALL_ID}-1" in ctx.room.remote_participants
    assert session.said == []
    assert session.input.enabled == [False] and session.output.enabled == [False]
    assert state["connected"] is True


async def test_bridge_pickup_mutes_the_agent_track() -> None:
    """A sentence for the caller can be playing when the phone picks up
    (the caller spoke while it rang). Turning output off does not stop it,
    so the bridge mutes the agent's audio track; video is left alone."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "answered"
    assert ctx.room.local_participant.audio_track.calls == ["mute"]
    assert ctx.room.local_participant.video_track.calls == []


async def test_bridge_give_back_unmutes_the_agent_track() -> None:
    """A silent line gives the caller back: the agent's track is unmuted."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}

    async def _silent(_identity: str) -> bool:
        return False

    out = await make_agent_bridge(  # type: ignore[arg-type]
        ctx, session, CALL_ID, state, watch=_silent
    )(BridgeRoute("+1", "+1", "ST", None, "Sam"))
    assert out.outcome == "no_answer"
    assert ctx.room.local_participant.audio_track.calls == ["mute", "unmute"]
    assert session.output.enabled == [False, True]


@pytest.mark.parametrize("flag", ["cancelled", "soft_cap_fired"])
async def test_bridge_pickup_keeps_speech_meant_for_both(flag: str) -> None:
    """At pickup the track stays on for the reply to a caller who asked to
    stop (they get the call back) and for a soft cap announcing to both."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}

    async def _dial(_req):
        state[flag] = True

    ctx.api.sip.create_sip_participant.side_effect = _dial
    await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert "mute" not in ctx.room.local_participant.audio_track.calls


async def test_bridge_pickup_survives_a_track_mute_error() -> None:
    """A track that cannot be muted is logged; the agent is still muted."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()

    def _broken() -> None:
        raise RuntimeError("ffi")

    ctx.room.local_participant.audio_track.mute = _broken  # type: ignore[method-assign]
    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "answered"
    assert session.output.enabled == [False]


@pytest.mark.parametrize(
    "status,expected", [(486, "busy"), (480, "no_answer"), (500, "failed")]
)
async def test_bridge_failure_keeps_agent(status, expected) -> None:
    ctx = FakeJobContext()
    ctx.api.sip.create_sip_participant.side_effect = SipCallError(
        "unavailable", "fail", status=200, metadata={"sip_status_code": str(status)}
    )
    session = FakeBridgeSession()
    state = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == expected and out.sip_status == status
    # The agent keeps hearing the caller while it rings: nothing to undo.
    assert session.input.enabled == [] and state["human"] is None


async def test_bridge_timeout_is_no_answer() -> None:
    ctx = FakeJobContext()
    ctx.api.sip.create_sip_participant.side_effect = asyncio.TimeoutError()
    session = FakeBridgeSession()
    state = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "no_answer" and out.sip_status is None
    assert state["human"] is None and state["connected"] is False
    assert session.input.enabled == []


def test_human_leg_disconnect_does_not_restamp_call() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": f"human-{CALL_ID}-1", "connected": False}
    p = FakeParticipant(
        identity=f"human-{CALL_ID}-1", reason=rtc.DisconnectReason.USER_REJECTED
    )
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    assert captured == {"status": None, "end_reason": None}
    assert ctx.shutdown_calls == []


async def test_caller_leaves_while_ringing_deletes_room() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": f"human-{CALL_ID}-1", "connected": False}
    p = FakeParticipant(
        identity="caller-x", reason=rtc.DisconnectReason.CLIENT_INITIATED
    )
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["caller_left"]
    assert captured["end_reason"] == CallEndReason.NORMAL_HANGUP.value


async def test_caller_hangup_ends_call_at_once() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": None, "connected": False}
    p = FakeParticipant(
        identity="caller-x", reason=rtc.DisconnectReason.CLIENT_INITIATED
    )
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["caller_left"]
    assert captured == {"status": None, "end_reason": "normal_hangup"}


def test_busy_ends_call_at_once() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": None, "connected": False}
    p = FakeParticipant(identity="caller-x", reason=rtc.DisconnectReason.USER_REJECTED)
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    assert ctx.shutdown_calls == ["busy"]
    assert captured == {"status": "busy", "end_reason": "user_rejected"}


def test_room_deleted_disconnect_does_not_end_call_again() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": None, "connected": False}
    p = FakeParticipant(identity="caller-x", reason=rtc.DisconnectReason.ROOM_DELETED)
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    assert ctx.shutdown_calls == []
    assert captured == {"status": None, "end_reason": None}


async def test_person_hangs_up_after_connect_ends_call() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": f"human-{CALL_ID}-1", "connected": True}
    p = FakeParticipant(
        identity=f"human-{CALL_ID}-1", reason=rtc.DisconnectReason.CLIENT_INITIATED
    )
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert captured["end_reason"] == CallEndReason.NORMAL_HANGUP.value
    assert ctx.delete_room_calls == 1


async def test_disconnect_without_handover_keeps_mapping() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": None, "connected": False}
    p = FakeParticipant(
        identity="caller-x", reason=rtc.DisconnectReason.USER_UNAVAILABLE
    )
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    status, end_reason = disconnect_reason_to_status(
        rtc.DisconnectReason.USER_UNAVAILABLE
    )
    assert captured == {"status": status, "end_reason": end_reason}
    assert ctx.shutdown_calls == [status]
    assert ctx.delete_room_calls == 0


def test_failed_dial_late_human_disconnect_keeps_call() -> None:
    """The dial failed and the handle already cleared bridge_state["human"];
    the contact leg's own disconnect must not be mistaken for the caller."""
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": None, "connected": False}
    p = FakeParticipant(
        identity=f"human-{CALL_ID}-1", reason=rtc.DisconnectReason.USER_UNAVAILABLE
    )
    handle_sip_disconnect(ctx, p, captured, state, CALL_ID)  # type: ignore[arg-type]
    assert captured == {"status": None, "end_reason": None}
    assert ctx.shutdown_calls == []
    assert ctx.delete_room_calls == 0


async def test_second_leg_after_handover_teardown_is_ignored() -> None:
    ctx = FakeJobContext()
    captured = {"status": None, "end_reason": None}
    state = {"human": f"human-{CALL_ID}-1", "connected": True}
    human = FakeParticipant(
        identity=f"human-{CALL_ID}-1", reason=rtc.DisconnectReason.CLIENT_INITIATED
    )
    caller = FakeParticipant(
        identity="caller-x", reason=rtc.DisconnectReason.ROOM_DELETED
    )
    handle_sip_disconnect(ctx, human, captured, state, CALL_ID)  # type: ignore[arg-type]
    handle_sip_disconnect(ctx, caller, captured, state, CALL_ID)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["handover_ended"]


# --- final review fixes ------------------------------------------------------


async def test_soft_cap_while_connected_unmutes_announces_and_drops_room() -> None:
    """A cap that fired before the answer and is still running once the
    handover connects re-enables the agent's audio, says the line to both
    people, then deletes the room so neither phone leg outlives the job."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state = {"human": f"human-{CALL_ID}-1", "connected": True}
    fired: list[bool] = []
    await soft_cap_announce_and_hangup(
        ctx,  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        CALL_ID,
        delay_seconds=0,
        on_fire=lambda: fired.append(True),
        bridge_state=state,
    )
    assert session.output.enabled == [True]
    assert session.said == [SPOKEN_LINES["en"].soft_cap]
    assert fired == [True]
    assert state["ending"] is True
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [SOFT_CAP_END_REASON]


async def test_soft_cap_without_handover_deletes_room() -> None:
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state = {"human": None, "connected": False}
    await soft_cap_announce_and_hangup(
        ctx,
        session,
        CALL_ID,
        delay_seconds=0,
        bridge_state=state,  # type: ignore[arg-type]
    )
    assert session.output.enabled == []
    assert session.said == [SPOKEN_LINES["en"].soft_cap]
    assert state["ending"] is True
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [SOFT_CAP_END_REASON]


@pytest.mark.parametrize("failure", [None, "announcement", "delete_room"])
async def test_soft_cap_stamps_reason_and_drops_room_before_shutdown(failure) -> None:
    """The phone leg must end before job shutdown finalizes the usage row,
    including when the goodbye or room API fails."""
    session = FakeAnnouncingSession()
    fired: list[bool] = []
    attempts = 3 if failure == "delete_room" else 1

    class Context(FakeJobContext):
        def delete_room(self):
            assert fired == [True]
            assert self.shutdown_calls == []
            if failure != "announcement":
                assert session.last_handle.played_out is True
            return super().delete_room()

        def shutdown(self, reason=""):
            assert self.delete_room_calls == attempts
            super().shutdown(reason)

    ctx = Context()
    if failure == "delete_room":
        ctx.delete_room_error = RuntimeError("room API unavailable")
    if failure == "announcement":

        def fail_say(*args, **kwargs):
            raise RuntimeError("TTS unavailable")

        session.say = fail_say

    await soft_cap_announce_and_hangup(
        ctx,
        session,
        CALL_ID,
        delay_seconds=0,
        on_fire=lambda: fired.append(True),
    )
    assert ctx.delete_room_calls == attempts
    assert ctx.shutdown_calls == [SOFT_CAP_END_REASON]


async def test_drop_handover_leg_deletes_room_once() -> None:
    """The shutdown path deletes the room when a contact leg is ringing or
    connected, and only once."""
    from hailhq.voicebot.agent import drop_handover_leg

    ctx = FakeJobContext()
    state = {"human": f"human-{CALL_ID}-1", "connected": False}
    await drop_handover_leg(ctx, state, CALL_ID)  # type: ignore[arg-type]
    await drop_handover_leg(ctx, state, CALL_ID)  # type: ignore[arg-type]
    assert ctx.delete_room_calls == 1
    assert state["ending"] is True


async def test_drop_handover_leg_skips_without_leg_or_after_teardown() -> None:
    from hailhq.voicebot.agent import drop_handover_leg

    ctx = FakeJobContext()
    await drop_handover_leg(ctx, {"human": None, "connected": False}, CALL_ID)  # type: ignore[arg-type]
    await drop_handover_leg(
        ctx,  # type: ignore[arg-type]
        {"human": f"human-{CALL_ID}-1", "connected": True, "ending": True},
        CALL_ID,
    )
    assert ctx.delete_room_calls == 0


async def test_agent_hangup_ignored_while_handover_connected() -> None:
    """After "Connected." the LLM still has end_call; it must not drop the
    two people."""
    captured: dict[str, str | None] = {"status": None, "end_reason": None}
    ctx = FakeJobContext()
    state = {"human": f"human-{CALL_ID}-1", "connected": True}
    hangup = make_agent_hangup(ctx, captured, state)  # type: ignore[arg-type]
    await hangup()
    assert ctx.delete_room_calls == 0
    assert ctx.shutdown_calls == []
    assert captured == {"status": None, "end_reason": None}


async def test_agent_hangup_while_ringing_marks_teardown() -> None:
    """Hanging up while the contact rings deletes the room once; the shutdown
    path must not delete it again."""
    from hailhq.voicebot.agent import drop_handover_leg

    captured: dict[str, str | None] = {"status": None, "end_reason": None}
    ctx = FakeJobContext()
    state = {"human": f"human-{CALL_ID}-1", "connected": False}
    await make_agent_hangup(ctx, captured, state)()  # type: ignore[arg-type]
    await drop_handover_leg(ctx, state, CALL_ID)  # type: ignore[arg-type]
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["agent_end_call"]


@pytest.mark.parametrize(
    "state",
    [
        {"human": f"human-{CALL_ID}-1", "connected": False},
        {"human": f"human-{CALL_ID}-1", "connected": True},
    ],
)
async def test_bridge_refuses_second_dial(state) -> None:
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "failed" and out.sip_status is None and out.ring_ms == 0
    assert ctx.api.sip.create_sip_participant.await_count == 0
    assert state["human"] == f"human-{CALL_ID}-1"
    assert session.input.enabled == [] and session.output.enabled == []


# --- no time limit after the contact answers ---------------------------------


async def test_bridge_answer_cancels_pending_soft_cap() -> None:
    """Once the contact answers, max_duration_seconds no longer applies: the
    bridge cancels the pending soft cap task so it never fires."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    fired: list[bool] = []
    cap = asyncio.create_task(
        soft_cap_announce_and_hangup(
            ctx,  # type: ignore[arg-type]
            session,  # type: ignore[arg-type]
            CALL_ID,
            delay_seconds=60,
            on_fire=lambda: fired.append(True),
            bridge_state=state,
        )
    )
    state["soft_cap_task"] = cap
    await asyncio.sleep(0)
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "answered"
    assert cap.done()
    assert fired == []
    assert SPOKEN_LINES["en"].soft_cap not in session.said
    assert ctx.shutdown_calls == []
    assert ctx.delete_room_calls == 0


async def test_bridge_answer_starts_the_handover_limit_from_the_answer() -> None:
    """The handover limit replaces the call limit: a new cap task counts from
    the answer, and when it fires it announces and ends both legs."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    fired: list[bool] = []
    cap = asyncio.create_task(asyncio.sleep(60))
    state["soft_cap_task"] = cap
    await asyncio.sleep(0)
    out = await make_agent_bridge(
        ctx,  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        CALL_ID,
        state,
        handover_seconds=0.01,  # type: ignore[arg-type]
        on_cap_fired=lambda: fired.append(True),
    )(BridgeRoute("+1", "+1", "ST", None, "Sam"))
    assert out.outcome == "answered"
    assert cap.cancelled()
    new_cap = state["soft_cap_task"]
    assert new_cap is not cap
    await new_cap
    assert fired == [True]
    assert SPOKEN_LINES["en"].soft_cap in session.said
    assert ctx.delete_room_calls == 1


async def test_bridge_answer_arms_handover_limit_without_initial_cap() -> None:
    """Disabling the agent call cap must not disable the handover cap."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(
        ctx,
        session,
        CALL_ID,
        state,
        handover_seconds=0.01,
    )(BridgeRoute("+1", "+1", "ST", None, "Sam"))
    assert out.outcome == "answered"
    assert "soft_cap_task" in state
    await state["soft_cap_task"]
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [SOFT_CAP_END_REASON]


@pytest.mark.parametrize("seconds,expected", [(0, None), (60, 145), (1800, 1885)])
async def test_handover_dial_has_native_duration_backstop(seconds, expected):
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    await make_agent_bridge(
        ctx, FakeBridgeSession(), CALL_ID, state, handover_seconds=seconds
    )(BridgeRoute("+1", "+1", "ST", None, "Sam"))
    cap = state.get("soft_cap_task")
    if cap is not None:
        cap.cancel()
        await asyncio.gather(cap, return_exceptions=True)
    req = ctx.api.sip.create_sip_participant.await_args.args[0]
    assert req.HasField("max_call_duration") is (expected is not None)
    if expected is not None:
        assert req.max_call_duration.seconds == expected


async def test_soft_cap_while_ringing_ends_both_legs() -> None:
    """Before the answer the limit still applies: a cap firing while the
    contact rings deletes the room (both legs) and ends the job."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state = {"human": f"human-{CALL_ID}-1", "connected": False}
    fired: list[bool] = []
    await soft_cap_announce_and_hangup(
        ctx,  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        CALL_ID,
        delay_seconds=0,
        on_fire=lambda: fired.append(True),
        bridge_state=state,
    )
    # Output is on while ringing; turning it on again is a no-op in the SDK.
    assert session.output.enabled == [True]
    # The track too: a contact who picked up may have muted it.
    assert ctx.room.local_participant.audio_track.calls == ["unmute"]
    assert session.said == [SPOKEN_LINES["en"].soft_cap]
    assert fired == [True]
    assert state["ending"] is True
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == [SOFT_CAP_END_REASON]


async def test_slow_answer_post_does_not_delay_the_mute() -> None:
    """The answer post runs in the background: a slow API never leaves the
    agent's audio on after the contact picks up."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    never = asyncio.Event()

    async def on_answered(_ring_ms: int) -> None:
        await never.wait()

    route = BridgeRoute("+1", "+1", "ST", None, "Sam", on_answered=on_answered)
    out = await asyncio.wait_for(
        make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
            route
        ),
        timeout=2,
    )
    assert out.outcome == "answered" and session.said == []
    assert session.input.enabled == [False] and session.output.enabled == [False]
    task = state["answer_task"]
    await asyncio.sleep(0)
    assert not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_shutdown_waits_briefly_for_answer_post(monkeypatch) -> None:
    from hailhq.voicebot.agent import finish_answer_post

    monkeypatch.setattr(agent_mod, "ANSWER_POST_SHUTDOWN_WAIT_SECONDS", 0.05)
    done: list[bool] = []

    async def quick() -> None:
        await asyncio.sleep(0.01)
        done.append(True)

    state: dict = {"answer_task": asyncio.create_task(quick())}
    await finish_answer_post(state, CALL_ID)
    assert done == [True]

    stuck = asyncio.create_task(asyncio.Event().wait())
    await finish_answer_post({"answer_task": stuck}, CALL_ID)
    assert stuck.cancelled()


@pytest.mark.parametrize(
    ("message", "spoken"),
    [
        ("Hello there", "Hello there. AI line."),
        (
            "Hi, I'm Dr. Lee's assistant. How can I help?",
            "Hi, I'm Dr. Lee's assistant. AI line. How can I help?",
        ),
        ("Need help?", "AI line. Need help?"),
        (
            "Hi, I am Mrs. Smith's assistant. How can I help?",
            "Hi, I am Mrs. Smith's assistant. AI line. How can I help?",
        ),
        (
            "Hi, this is Prof. J. Lee! How can I help?",
            "Hi, this is Prof. J. Lee! AI line. How can I help?",
        ),
        ("Hi, I am Al. How can I help?", "Hi, I am Al. AI line. How can I help?"),
    ],
)
def test_greeting_with_ai_line(message, spoken):
    from hailhq.voicebot.agent import greeting_with_ai_line

    assert greeting_with_ai_line(message, "AI line.") == spoken


async def test_other_party_finds_the_caller(monkeypatch):

    class Result:
        def one_or_none(self):
            return ("org", "inbound", "+447700900100", "+12025550100")

    class Session:
        async def execute(self, _stmt):
            return Result()

    @asynccontextmanager
    async def scope():
        yield Session()

    seen = {}

    async def find(_session, org, number):
        seen["number"] = number
        return DirectoryEntry(
            name="Sam", has_email=True, has_phone=True, source="member"
        )

    monkeypatch.setattr(agent_mod, "session_scope", scope)
    monkeypatch.setattr(agent_mod, "find_by_phone", find)
    entry, member = await agent_mod.line_party(UUID(int=1))
    assert member is True
    assert seen["number"] == "+447700900100"
    assert entry.name == "Sam" and entry.source == "member"


async def test_line_party_member_check_ignores_the_name_and_fails_closed(
    monkeypatch,
):
    """Any member with the number gets setup help, named or not; a failed
    lookup counts as a customer."""

    class Result:
        def one_or_none(self):
            return ("org", "outbound", "+12025550100", "+12025550123")

    class Session:
        async def execute(self, _stmt):
            return Result()

    @asynccontextmanager
    async def scope():
        yield Session()

    seen = {}

    async def has_member(_session, org, number):
        seen["number"] = number
        return True

    async def unnamed(_session, _org, _number):
        return None  # no name on the member: find_by_phone names nobody

    monkeypatch.setattr(agent_mod, "session_scope", scope)
    monkeypatch.setattr(agent_mod, "find_by_phone", unnamed)
    monkeypatch.setattr(agent_mod, "has_member_phone", has_member)
    assert await agent_mod.line_party(UUID(int=1)) == (None, True)
    assert seen["number"] == "+12025550123"

    @asynccontextmanager
    async def refused():
        raise ConnectionRefusedError
        yield

    monkeypatch.setattr(agent_mod, "session_scope", refused)
    assert await agent_mod.line_party(UUID(int=1)) == (None, False)


async def test_a_failed_member_check_keeps_the_entry(monkeypatch):

    class Result:
        def one_or_none(self):
            return ("org", "inbound", "+12025550123", "+12025550100")

    class Session:
        async def execute(self, _stmt):
            return Result()

    @asynccontextmanager
    async def scope():
        yield Session()

    contact = DirectoryEntry(
        name="Sam", has_email=False, has_phone=True, source="contact"
    )

    async def find(_session, _org, _number):
        return contact

    async def broken(_session, _org, _number):
        raise RuntimeError("member table gone")

    monkeypatch.setattr(agent_mod, "session_scope", scope)
    monkeypatch.setattr(agent_mod, "find_by_phone", find)
    monkeypatch.setattr(agent_mod, "has_member_phone", broken)
    assert await agent_mod.line_party(UUID(int=1)) == (contact, False)


async def test_other_party_is_none_on_any_failure(monkeypatch):

    @asynccontextmanager
    async def refused():
        raise ConnectionRefusedError
        yield

    monkeypatch.setattr(agent_mod, "session_scope", refused)
    assert await agent_mod.line_party(UUID(int=1)) == (None, False)

    class Session:
        async def execute(self, _stmt):
            await asyncio.Event().wait()

    @asynccontextmanager
    async def stuck():
        yield Session()

    monkeypatch.setattr(agent_mod, "session_scope", stuck)
    monkeypatch.setattr(agent_mod, "_OTHER_PARTY_TIMEOUT_SECONDS", 0.01)
    assert await agent_mod.line_party(UUID(int=1)) == (None, False)


async def test_one_time_budget_covers_the_session_close(monkeypatch):
    """A session close that stalls (a reset against a stuck server) is
    bounded too, and the entry already found is kept."""

    class Result:
        def one_or_none(self):
            return ("org", "inbound", "+12025550123", "+12025550100")

    class Session:
        async def execute(self, _stmt):
            return Result()

    @asynccontextmanager
    async def stalls_on_close():
        yield Session()
        await asyncio.Event().wait()

    contact = DirectoryEntry(
        name="Sam", has_email=False, has_phone=True, source="contact"
    )

    async def find(_session, _org, _number):
        return contact

    async def member(_session, _org, _number):
        return True

    monkeypatch.setattr(agent_mod, "session_scope", stalls_on_close)
    monkeypatch.setattr(agent_mod, "find_by_phone", find)
    monkeypatch.setattr(agent_mod, "has_member_phone", member)
    monkeypatch.setattr(agent_mod, "_OTHER_PARTY_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(agent_mod, "_MEMBER_CHECK_SECONDS", 0.02)
    # The member check said yes, but the lookup never finished: a timeout
    # gives no setup steps, and keeps the entry.
    assert await asyncio.wait_for(agent_mod.line_party(UUID(int=1)), 1) == (
        contact,
        False,
    )


async def test_a_stalled_query_and_a_stalled_close_never_hold_up_the_call(
    monkeypatch,
):
    """The query outlives the deadline and the session close stalls too (a
    dead connection): the call still gets an answer within the budget."""

    class Session:
        async def execute(self, _stmt):
            await asyncio.Event().wait()

    @asynccontextmanager
    async def dead():
        try:
            yield Session()
        finally:
            await asyncio.shield(asyncio.Event().wait())

    monkeypatch.setattr(agent_mod, "session_scope", dead)
    monkeypatch.setattr(agent_mod, "_OTHER_PARTY_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(agent_mod, "_MEMBER_CHECK_SECONDS", 0.02)
    assert await asyncio.wait_for(agent_mod.line_party(UUID(int=1)), 1) == (
        None,
        False,
    )


async def test_a_slow_directory_lookup_leaves_the_member_check_its_share(
    monkeypatch,
):
    """The member check runs on a fresh session: the cut-off query may still
    hold the first session's connection."""

    class Result:
        def one_or_none(self):
            return ("org", "inbound", "+12025550123", "+12025550100")

    sessions = []

    class Session:
        def __init__(self):
            self.busy = False

        async def execute(self, _stmt):
            if self.busy:
                raise RuntimeError("another operation is in progress")
            return Result()

    @asynccontextmanager
    async def scope():
        session = Session()
        sessions.append(session)
        yield session

    async def slow_find(session, _org, _number):
        session.busy = True
        await asyncio.Event().wait()

    async def member(session, _org, _number):
        await session.execute(None)
        return True

    monkeypatch.setattr(agent_mod, "session_scope", scope)
    monkeypatch.setattr(agent_mod, "find_by_phone", slow_find)
    monkeypatch.setattr(agent_mod, "has_member_phone", member)
    monkeypatch.setattr(agent_mod, "_OTHER_PARTY_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(agent_mod, "_MEMBER_CHECK_SECONDS", 0.1)
    assert await agent_mod.line_party(UUID(int=1)) == (None, True)
    assert len(sessions) == 2


async def test_a_failed_directory_lookup_skips_the_member_check(monkeypatch):
    """Only a lookup cut off by its deadline gets the member check; an error
    means no setup steps."""

    class Result:
        def one_or_none(self):
            return ("org", "inbound", "+12025550123", "+12025550100")

    class Session:
        async def execute(self, _stmt):
            return Result()

    @asynccontextmanager
    async def scope():
        yield Session()

    async def broken_find(_session, _org, _number):
        raise RuntimeError("directory table gone")

    member = AsyncMock(return_value=True)
    monkeypatch.setattr(agent_mod, "session_scope", scope)
    monkeypatch.setattr(agent_mod, "find_by_phone", broken_find)
    monkeypatch.setattr(agent_mod, "has_member_phone", member)
    assert await agent_mod.line_party(UUID(int=1)) == (None, False)
    member.assert_not_awaited()


async def test_cancelling_the_line_lookup_cancels_its_task(monkeypatch):
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Session:
        async def execute(self, _stmt):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    @asynccontextmanager
    async def scope():
        yield Session()

    monkeypatch.setattr(agent_mod, "session_scope", scope)
    lookup = asyncio.create_task(agent_mod.line_party(UUID(int=1)))
    await started.wait()
    lookup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lookup
    await asyncio.wait_for(cancelled.wait(), 1)


async def test_known_name_reaches_the_stt_as_a_keyterm():
    """update_options before session.start stores the term; the session
    hands it to the Deepgram STT when the activity starts (livekit-agents
    1.8.8 keyterm_detection.py, KeytermDetector.start)."""
    from livekit.agents import AgentSession
    from livekit.plugins import deepgram as deepgram_plugin

    stt = deepgram_plugin.STT(model="nova-3", api_key="dg-test")
    session = AgentSession(stt=stt)
    session.update_options(keyterms=["Sam"])
    assert session.keyterms == ["Sam"]
    session._keyterm_detector.start(session, stt=stt)
    assert stt._opts.keyterm == ["Sam"]


# --- plain forward ----------------------------------------------------------


async def test_bridge_connects_whoever_picks_up() -> None:
    """A plain forward: whoever answers, voicemail included, is connected.
    The agent says nothing to them, the answer is posted, and the agent
    stays muted."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    answered: list[int] = []

    async def _post(ring_ms: int) -> None:
        answered.append(ring_ms)

    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+33600000000", "+1", "ST", None, "Rym", on_answered=_post)
    )
    await state["answer_task"]
    assert out.outcome == "answered" and len(answered) == 1
    assert session.said == [] and state["connected"] is True
    assert session.input.enabled == [False] and session.output.enabled == [False]
    ctx.api.room.remove_participant.assert_not_awaited()


async def test_bridge_contact_gone_at_pickup_gives_the_caller_back() -> None:
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}

    async def dial(_req):
        # Answered, then hung up before the bridge looked.
        ctx.room.remote_participants.pop(f"human-{CALL_ID}-1", None)

    ctx.api.sip.create_sip_participant.side_effect = dial
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "no_answer"
    assert session.input.enabled == [False, True]
    assert session.output.enabled == [False, True]
    assert state["human"] is None and state["connected"] is False


def _watch(spoke):
    seen: list[str] = []

    async def watch(identity: str) -> bool:
        seen.append(identity)
        if isinstance(spoke, Exception):
            raise spoke
        return spoke

    return watch, seen


async def test_bridge_silent_line_gives_the_caller_back() -> None:
    """A mailbox that answers and never makes a sound: after the silence
    check the leg is dropped, the agent is unmuted, no answer is reported,
    and the call's time limit stays."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    soft_cap = asyncio.create_task(asyncio.sleep(3600))
    state: dict = {"human": None, "connected": False, "soft_cap_task": soft_cap}
    answered: list[int] = []

    async def _post(ring_ms: int) -> None:
        answered.append(ring_ms)

    watch, seen = _watch(False)
    out = await make_agent_bridge(
        ctx, session, CALL_ID, state, watch=watch  # type: ignore[arg-type]
    )(BridgeRoute("+1", "+1", "ST", None, "Sam", on_answered=_post))
    assert out.outcome == "no_answer" and seen == [f"human-{CALL_ID}-1"]
    req = ctx.api.room.remove_participant.await_args.args[0]
    assert req.identity == f"human-{CALL_ID}-1"
    assert answered == [] and session.said == []
    assert session.input.enabled == [False, True]
    assert session.output.enabled == [False, True]
    assert state["human"] is None and state["connected"] is False
    assert state["soft_cap_task"] is soft_cap and not soft_cap.done()
    soft_cap.cancel()
    await asyncio.gather(soft_cap, return_exceptions=True)


@pytest.mark.parametrize("spoke", [True, RuntimeError("vad down")])
async def test_bridge_speech_or_failed_check_connects(spoke) -> None:
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    answered: list[int] = []

    async def _post(ring_ms: int) -> None:
        answered.append(ring_ms)

    watch, _ = _watch(spoke)
    out = await make_agent_bridge(
        ctx, session, CALL_ID, state, watch=watch  # type: ignore[arg-type]
    )(BridgeRoute("+1", "+1", "ST", None, "Sam", on_answered=_post))
    await state["answer_task"]
    assert out.outcome == "answered" and len(answered) == 1
    assert session.input.enabled == [False] and session.output.enabled == [False]
    ctx.api.room.remove_participant.assert_not_awaited()


async def test_bridge_silent_leg_that_will_not_drop_ends_the_call() -> None:
    ctx = FakeJobContext()
    ctx.api.room.remove_participant.side_effect = RuntimeError("livekit down")
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    watch, _ = _watch(False)
    out = await make_agent_bridge(
        ctx, session, CALL_ID, state, watch=watch  # type: ignore[arg-type]
    )(BridgeRoute("+1", "+1", "ST", None, "Sam"))
    assert out.outcome == "failed"
    assert ctx.api.room.remove_participant.await_count == 2
    assert ctx.delete_room_calls == 1 and ctx.shutdown_calls == ["handover_leg_stuck"]


# --- cancel while it rings ----------------------------------------------------


async def test_cancel_stops_a_ringing_dial() -> None:
    """The caller said stop: the ringing leg is removed, the pending dial is
    cancelled, and the bridge reports cancelled with the agent untouched."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    ringing = asyncio.Event()

    async def dial(req):
        ctx._join(req)  # ringing in its ring room
        ringing.set()
        await asyncio.sleep(3600)

    ctx.api.sip.create_sip_participant.side_effect = dial
    bridge = make_agent_bridge(ctx, session, CALL_ID, state)  # type: ignore[arg-type]
    cancel = make_bridge_cancel(ctx, CALL_ID, state)  # type: ignore[arg-type]
    task = asyncio.create_task(bridge(BridgeRoute("+1", "+1", "ST", None, "Sam")))
    await ringing.wait()
    assert await cancel() is True
    out = await task
    assert out.outcome == "cancelled"
    # Hung up with its ring room; it never reached the caller's room.
    leg = f"human-{CALL_ID}-1"
    assert ctx.deleted_rooms == [ring_room.ring_room_name(ctx.room.name, leg)]
    assert leg not in ctx.room.remote_participants
    assert state["human"] is None and "dial_task" not in state
    assert "cancelled" not in state
    assert session.input.enabled == [] and session.output.enabled == []


async def test_cancel_races_the_pickup() -> None:
    """The phone picked up just as the caller said stop: the leg is dropped
    and the agent keeps the caller."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    cancel = make_bridge_cancel(ctx, CALL_ID, state)  # type: ignore[arg-type]

    async def dial(req):
        ctx._join(req)
        state["cancelled"] = True  # cancel arrived; the dial already returned

    ctx.api.sip.create_sip_participant.side_effect = dial
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "cancelled" and state["connected"] is False
    # Hung up in its ring room: the contact never heard the call.
    leg = f"human-{CALL_ID}-1"
    assert ctx.deleted_rooms == [ring_room.ring_room_name(ctx.room.name, leg)]
    ctx.api.room.move_participant.assert_not_awaited()
    assert session.input.enabled == [False, True]
    assert await cancel() is False


async def test_shutdown_cancel_during_a_cancelled_dial_reaches_the_caller() -> None:
    """The caller asked to stop the handover and the job shuts down at the
    same time: the bridge task's own cancel is not taken for the dial's."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    ringing = asyncio.Event()

    async def dial(_req):
        ringing.set()
        await asyncio.sleep(3600)

    ctx.api.sip.create_sip_participant.side_effect = dial
    bridge = make_agent_bridge(ctx, session, CALL_ID, state)  # type: ignore[arg-type]
    task = asyncio.create_task(bridge(BridgeRoute("+1", "+1", "ST", None, "Sam")))
    await ringing.wait()
    dial_task = state["dial_task"]
    state["cancelled"] = True  # the stop request, as make_bridge_cancel sets it
    task.cancel()  # the job shutdown; it also cancels the awaited dial

    with pytest.raises(asyncio.CancelledError):
        await task
    assert dial_task.cancelled()


async def test_stop_request_after_an_earlier_cancel_still_returns_cancelled() -> None:
    """A task that already caught a cancel then runs the handover: the
    caller's stop is still an outcome, not a cancel of the task."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    ringing = asyncio.Event()

    async def dial(_req):
        ringing.set()
        await asyncio.sleep(3600)

    ctx.api.sip.create_sip_participant.side_effect = dial
    bridge = make_agent_bridge(ctx, session, CALL_ID, state)  # type: ignore[arg-type]
    cancel = make_bridge_cancel(ctx, CALL_ID, state)  # type: ignore[arg-type]

    async def after_a_cancel():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass  # cancelling() stays 1
        return await bridge(BridgeRoute("+1", "+1", "ST", None, "Sam"))

    task = asyncio.create_task(after_a_cancel())
    await asyncio.sleep(0)
    task.cancel()
    await ringing.wait()
    assert await cancel() is True
    assert (await task).outcome == "cancelled"


async def test_a_late_pickup_after_a_cancel_never_hears_the_call() -> None:
    """The phone rang on after the caller said stop and its contact picked
    up: the leg joins its own ring room, not the call, and is hung up there.
    A new dial may start meanwhile: it has its own identity."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    ringing = asyncio.Event()

    async def dial(_req):
        ringing.set()
        await asyncio.sleep(3600)

    ctx.api.sip.create_sip_participant.side_effect = dial
    bridge = make_agent_bridge(ctx, session, CALL_ID, state)  # type: ignore[arg-type]
    cancel = make_bridge_cancel(ctx, CALL_ID, state)  # type: ignore[arg-type]
    task = asyncio.create_task(bridge(BridgeRoute("+1", "+1", "ST", None, "Sam")))
    await ringing.wait()
    assert await cancel() is True
    assert (await task).outcome == "cancelled"
    old = f"human-{CALL_ID}-1"
    old_room = ring_room.ring_room_name(ctx.room.name, old)
    # Still watched for a late pickup in its ring room.
    assert old in ring_room.ring_rooms(state)
    # A new dial starts at once, under its own identity.
    ctx.api.sip.create_sip_participant.side_effect = ctx._join
    second = await bridge(BridgeRoute("+1", "+1", "ST", None, "Alex"))
    assert second.outcome == "answered"
    assert f"human-{CALL_ID}-2" in ctx.room.remote_participants
    # The first phone rang on and its contact picked up.
    late = fake_room(old_room)
    joined = SimpleNamespace(identity=old, kind=None, attributes={})
    late.remote_participants[old] = joined
    late.emit("participant_connected", joined)
    for _ in range(20):
        await asyncio.sleep(0)
    assert old_room in ctx.deleted_rooms
    assert old not in ctx.room.remote_participants
    assert old not in ring_room.ring_rooms(state)
    assert f"human-{CALL_ID}-2" in ctx.room.remote_participants


async def test_cancel_of_a_handover_ring_hangs_up_its_ring_room(flow_check) -> None:
    """A call flow handover ring rings in its own room: the cancel ends the
    dial, and the leg is watched and hung up there, never in the call."""
    ctx = FakeJobContext()
    ringing = asyncio.Event()

    async def dial(_req):
        ringing.set()
        await asyncio.Event().wait()

    ctx.api.sip.create_sip_participant.side_effect = dial
    state: dict = {"human": None, "connected": False}
    bridge = asyncio.ensure_future(
        make_agent_bridge(ctx, FakeBridgeSession(), CALL_ID, state)(  # type: ignore[arg-type]
            _ring_route()
        )
    )
    await asyncio.wait_for(ringing.wait(), 1)
    leg = f"human-{CALL_ID}-1"
    cancel = make_bridge_cancel(ctx, CALL_ID, state)  # type: ignore[arg-type]
    assert await cancel() is True
    out = await asyncio.wait_for(bridge, 1)
    assert out.outcome == "cancelled"
    assert "stray_legs" not in state
    # The phone picks up late, in its own room: hung up with that room.
    ring_room = fake_room(f"{ctx.room.name}-{leg}")
    joined = SimpleNamespace(identity=leg)
    ring_room.remote_participants[leg] = joined
    ring_room.emit("participant_connected", joined)
    for _ in range(20):
        await asyncio.sleep(0)
    assert ctx.deleted_rooms == [ring_room.name]
    assert leg not in ctx.room.remote_participants


async def test_leg_that_hangs_up_at_once_gives_the_caller_back() -> None:
    """A carrier message ("this number is not available") makes a sound and
    hangs up: within the settle window that is no answer. The agent takes
    the caller back and nothing is reported answered."""
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    answered: list[int] = []

    async def _post(ring_ms: int) -> None:
        answered.append(ring_ms)

    async def watch(identity: str) -> bool:
        async def _hang_up():
            await asyncio.sleep(0.01)
            ctx.room.remote_participants.pop(identity, None)
            # The disconnect handler leaves a settling leg to the bridge.
            handle_sip_disconnect(
                ctx,  # type: ignore[arg-type]
                FakeParticipant(identity, rtc.DisconnectReason.CLIENT_INITIATED),
                {"status": None, "end_reason": None},
                state,
                CALL_ID,
            )

        asyncio.ensure_future(_hang_up())
        return True

    out = await make_agent_bridge(
        ctx, session, CALL_ID, state, watch=watch  # type: ignore[arg-type]
    )(BridgeRoute("+1", "+1", "ST", None, "Sam", on_answered=_post))
    assert out.outcome == "no_answer" and answered == []
    assert state["connected"] is False and state["human"] is None
    assert ctx.shutdown_calls == [] and ctx.delete_room_calls == 0
    assert session.input.enabled == [False, True]
    assert session.output.enabled == [False, True]


def test_disconnect_of_an_earlier_dial_leg_is_ignored() -> None:
    ctx = FakeJobContext()
    state = {"human": f"human-{CALL_ID}-2", "connected": True}
    p = FakeParticipant(f"human-{CALL_ID}-1", rtc.DisconnectReason.CLIENT_INITIATED)
    handle_sip_disconnect(ctx, p, {"status": None, "end_reason": None}, state, CALL_ID)  # type: ignore[arg-type]
    assert ctx.shutdown_calls == []


async def test_stuck_leg_after_a_cancel_is_recorded_failed() -> None:
    """The phone picked up as the caller said stop, and the leg cannot be
    dropped: the call ends, and the outcome says failed, not cancelled."""
    ctx = FakeJobContext()
    ctx.api.room.delete_room.side_effect = RuntimeError("livekit down")
    ctx.api.room.remove_participant.side_effect = RuntimeError("livekit down")
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}

    async def dial(req):
        ctx._join(req)
        state["cancelled"] = True

    ctx.api.sip.create_sip_participant.side_effect = dial
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+1", "+1", "ST", None, "Sam")
    )
    assert out.outcome == "failed"
    assert ctx.shutdown_calls == ["ring_leg_stuck"]


async def test_cancel_with_nothing_ringing() -> None:
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    assert await make_bridge_cancel(ctx, CALL_ID, state)() is False  # type: ignore[arg-type]
    connected: dict = {"human": f"human-{CALL_ID}-1", "connected": True}
    assert await make_bridge_cancel(ctx, CALL_ID, connected)() is False  # type: ignore[arg-type]
    ctx.api.room.remove_participant.assert_not_awaited()


async def test_soft_cap_during_reply_check_unmutes_for_goodbye() -> None:
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": f"human-{CALL_ID}-1", "connected": False}
    await soft_cap_announce_and_hangup(
        ctx, session, CALL_ID, 0, bridge_state=state  # type: ignore[arg-type]
    )
    assert session.output.enabled == [True]
    assert ctx.delete_room_calls == 1


async def test_speak_greeting_speaks_built_in_line_in_call_language():
    session = FakeAnnouncingSession()
    await speak_greeting(session, {"org_name": "Acme"}, language="sv")
    assert session.say_calls == [("Hej, jag är en AI som ringer från Acme.", True)]

    session = FakeAnnouncingSession()
    await speak_greeting(
        session,
        {
            "direction": "inbound",
            "org_name": "Acme",
            "first_message": "Hej! Hur kan jag hjälpa dig?",
        },
        language="sv",
    )
    assert session.say_calls == [
        ("Hej! Jag är en AI som svarar för Acme. Hur kan jag hjälpa dig?", False)
    ]


@pytest.mark.parametrize(
    ("message", "spoken"),
    [
        ("您好！请问有什么可以帮您？", "您好！ AI line. 请问有什么可以帮您？"),
        ("请问有什么可以帮您？", "AI line. 请问有什么可以帮您？"),
        ("こんにちは。", "こんにちは。 AI line."),
        ("كيف يمكنني مساعدتك؟", "AI line. كيف يمكنني مساعدتك؟"),
        ("नमस्ते। आप कैसे हैं?", "नमस्ते। AI line. आप कैसे हैं?"),
        ("Πώς μπορώ να βοηθήσω;", "AI line. Πώς μπορώ να βοηθήσω;"),
        ("Soy la Sra. García. ¿Le ayudo?", "Soy la Sra. García. AI line. ¿Le ayudo?"),
    ],
)
def test_greeting_with_ai_line_in_other_languages(message, spoken):
    from hailhq.voicebot.agent import greeting_with_ai_line

    assert greeting_with_ai_line(message, "AI line.") == spoken


# Every tool name a call can have: the built-ins and cancel_transfer, which
# comes with transfer_call.
_ALL_TOOL_NAMES = {s.name for s in call_tools()} | {transfer_call.CANCEL_SPEC.name}


def _hail_prompts(tool_names):
    """Every Hail-written text a call's model reads, fitted to ``tool_names``:
    the call prompts, the menu prompt, and the descriptions of the call's
    tools (as the voicebot fits them)."""
    contact = other_party_section("Sam Lee", can_email=True, tool_names=tool_names)
    talk = {
        "transport": "browser",
        "browser_trial": True,
        "setup_steps": ["text", "email"],
    }
    member = DirectoryEntry("Sam Lee", True, False, "member")
    every = tool_names
    if every is None:
        every = [s.name for s in call_tools()]
    calls = [
        build_instructions(
            "Book a table.", direction, other_party=contact, tool_names=tool_names
        )
        for direction in ("inbound", "outbound")
    ]
    calls.append(other_party_text(talk, member, every))
    descriptions = [
        fit_to_tools(s.description, tool_names)
        for s in (*call_tools(), transfer_call.CANCEL_SPEC)
        if tool_names is None or s.name in tool_names
    ]
    return [
        *calls,
        ivr_navigation_instructions("Press 1.", tool_names),
        *descriptions,
    ]


def _names(tool: str, text: str) -> bool:
    return (
        re.search(rf"(?<![A-Za-z0-9_]){re.escape(tool)}(?![A-Za-z0-9_])", text)
        is not None
    )


@pytest.mark.parametrize("missing", sorted(_ALL_TOOL_NAMES))
def test_no_prompt_names_a_tool_the_call_lacks(missing):
    """A prompt that names a missing tool makes the model write the name as
    text, and the voice reads it aloud. Checked for every tool, so a new tool
    or prompt sentence is covered without a new test."""
    have = sorted(_ALL_TOOL_NAMES - {missing})
    for text in _hail_prompts(have):
        # Whole names: "extend_call" is not "end_call".
        assert not _names(missing, text)


def test_an_empty_tools_list_gets_no_missing_tool_names():
    """`tools: []` leaves only the every-call tools: many tools are missing
    at once."""
    have = {s.name for s in call_tools() if s.on_every_call}
    for text in _hail_prompts(sorted(have)):
        for name in _ALL_TOOL_NAMES - have:
            assert not _names(name, text)


def _email_run_descriptions():
    return [
        s.description
        for s in (
            read_email.SPEC,
            list_contacts.EMAIL_RUN_SPEC,
            send_email.EMAIL_RUN_SPEC,
            send_sms.EMAIL_RUN_SPEC,
        )
    ]


def test_every_tool_line_is_still_in_its_prompt():
    """A reworded prompt sentence would stop matching its ToolLine, and the
    swap would silently stop working."""
    email = [build_email_instructions("Answer mail."), *_email_run_descriptions()]
    full = "\n".join([*_hail_prompts(None), *email])
    for line in (*TOOL_LINES, *IVR_TOOL_LINES):
        assert line.text.replace("{name}", "Sam Lee") in full, line.text


# --- Phone check code call ---------------------------------------------------

PHONE_CHECK_CODE = "482913"


class _CodeRoom:
    """The code call's room with the dialed phone's SIP leg in it."""

    def __init__(self, status: str = SIP_CALL_STATUS_ACTIVE) -> None:
        self.name = f"hail-{CALL_ID}"
        self.remote_participants = {
            "phone": SimpleNamespace(
                kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
                identity=f"phone-check-{CALL_ID}",
                attributes={SIP_CALL_STATUS_ATTRIBUTE: status},
            )
        }
        self.handlers: dict[str, list] = {}

    def on(self, event, handler=None):
        self.handlers.setdefault(event, []).append(handler)
        return handler

    def off(self, event, handler):
        self.handlers[event].remove(handler)


def _code_ctx(status: str = SIP_CALL_STATUS_ACTIVE, language: str = "fr"):
    return SimpleNamespace(
        room=_CodeRoom(status),
        job=SimpleNamespace(
            metadata=json.dumps(
                {
                    "call_id": str(CALL_ID),
                    "phone_check_code": PHONE_CHECK_CODE,
                    "phone_check_language": language,
                }
            )
        ),
        connect=AsyncMock(),
        delete_room=AsyncMock(),
        shutdown=Mock(),
    )


@pytest.fixture()
def line_session(monkeypatch):
    """The TTS-only session that says the line, and what else could start."""
    sess = MagicMock()
    sess.start = AsyncMock()
    sess.say = AsyncMock()
    sess.aclose = AsyncMock()
    session_cls = MagicMock(return_value=sess)
    monkeypatch.setattr(agent_mod, "AgentSession", session_cls)
    monkeypatch.setattr(agent_mod, "build_tts", MagicMock(return_value=object()))
    org_configs = AsyncMock()
    monkeypatch.setattr(agent_mod, "resolve_org_configs", org_configs)
    events = AsyncMock()
    monkeypatch.setattr(agent_mod, "write_call_event", events)
    return SimpleNamespace(
        session=sess, cls=session_cls, org_configs=org_configs, events=events
    )


async def test_phone_check_call_says_the_code_twice_then_hangs_up(line_session):
    ctx = _code_ctx()
    await entrypoint(ctx)  # type: ignore[arg-type]
    spaced = " ".join(PHONE_CHECK_CODE)
    line = SPOKEN_LINES["fr"].phone_check_code.format(code=spaced)
    line_session.session.say.assert_awaited_once_with(line, allow_interruptions=False)
    assert line.count(spaced) == 2
    # Only a voice for the line: no conversation, no transcript, no events.
    assert line_session.cls.call_args.kwargs.keys() == {"tts"}
    assert line_session.session.start.await_args.kwargs["record"] is False
    line_session.org_configs.assert_not_awaited()
    line_session.events.assert_not_awaited()
    ctx.delete_room.assert_awaited_once()
    ctx.shutdown.assert_called_once_with(reason="phone_check")


async def test_phone_check_call_unknown_language_is_english(line_session):
    ctx = _code_ctx(language="xx")
    await entrypoint(ctx)  # type: ignore[arg-type]
    line_session.session.say.assert_awaited_once_with(
        SPOKEN_LINES["en"].phone_check_code.format(code=" ".join(PHONE_CHECK_CODE)),
        allow_interruptions=False,
    )


async def test_phone_check_call_not_answered_says_nothing(line_session, monkeypatch):
    monkeypatch.setattr(agent_mod, "PHONE_CHECK_ANSWER_WAIT_SECONDS", 0.01)
    ctx = _code_ctx(status="ringing")
    await entrypoint(ctx)  # type: ignore[arg-type]
    line_session.session.say.assert_not_awaited()
    ctx.delete_room.assert_awaited_once()
    ctx.shutdown.assert_called_once_with(reason="phone_check")


async def test_phone_check_call_never_logs_the_code(line_session, caplog):
    line_session.session.say.side_effect = RuntimeError(
        f"tts failed on {PHONE_CHECK_CODE}"
    )
    ctx = _code_ctx()
    with caplog.at_level("DEBUG"):
        await entrypoint(ctx)  # type: ignore[arg-type]
    for record in caplog.records:
        text = record.getMessage() + (record.exc_text or "")
        assert PHONE_CHECK_CODE not in text
        assert " ".join(PHONE_CHECK_CODE) not in text
    ctx.delete_room.assert_awaited_once()


def test_phone_check_answer_wait_covers_setup_and_ring() -> None:
    """The wait starts when the voicebot joins, before the API dials: it
    must cover the call set-up as well as the ring time."""
    assert agent_mod.PHONE_CHECK_ANSWER_WAIT_SECONDS >= (
        PHONE_CHECK_SETUP_SECONDS + PHONE_CHECK_RING_SECONDS
    )


# --- a call flow's handover ring ----------------------------------------------


@pytest.fixture()
def flow_check(monkeypatch):
    """The answer check's outside world: the key press verdict, no speech
    synthesis, a call that is not recorded."""
    from hailhq.voicebot import answer_check

    seen: dict[str, Any] = {"press_1": [], "passes": True}

    async def press_1(_room, _audio, leg, **kw):
        seen["press_1"].append((leg, kw))
        return seen["passes"]

    async def synthesize(_text, _language):
        return []

    async def not_recorded(_call_id):
        return False

    monkeypatch.setattr(answer_check, "press_1", press_1)
    monkeypatch.setattr(answer_check, "synthesize", synthesize)
    monkeypatch.setattr(agent_mod, "is_recorded", not_recorded)
    return seen


def _ring_route(to: str = "+14155550120", **over) -> BridgeRoute:
    kwargs = {"ring_seconds": 45, "answer_check": "press_1"}
    kwargs.update(over)
    return BridgeRoute(to, "+14155550100", "ST_x", None, "Sam", **kwargs)


async def test_handover_ring_stop_while_joining_dials_nobody(
    flow_check, monkeypatch
) -> None:
    joining, release = asyncio.Event(), asyncio.Event()

    async def slow_connect(self, url, token):
        joining.set()
        await release.wait()

    monkeypatch.setattr(FakeRoom, "connect", slow_connect)
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    bridge = asyncio.ensure_future(
        make_agent_bridge(ctx, FakeBridgeSession(), CALL_ID, state)(  # type: ignore[arg-type]
            _ring_route()
        )
    )
    await asyncio.wait_for(joining.wait(), 1)
    cancel = make_bridge_cancel(ctx, CALL_ID, state)  # type: ignore[arg-type]
    assert await cancel() is True
    release.set()
    out = await asyncio.wait_for(bridge, 1)
    assert out.outcome == "cancelled"
    ctx.api.sip.create_sip_participant.assert_not_awaited()


async def test_handover_ring_unconfirmed_hang_up_is_failed(
    flow_check, monkeypatch
) -> None:
    flow_check["passes"] = False

    async def refused(*_a, **_k):
        return False

    monkeypatch.setattr(ring_room, "drop_room", refused)
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, FakeBridgeSession(), CALL_ID, state)(  # type: ignore[arg-type]
        _ring_route()
    )
    assert out.outcome == "failed"


async def test_handover_ring_uses_node_ring_seconds(flow_check) -> None:
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, FakeBridgeSession(), CALL_ID, state)(  # type: ignore[arg-type]
        _ring_route()
    )
    assert out.outcome == "answered"
    req = ctx.api.sip.create_sip_participant.await_args.args[0]
    assert req.ringing_timeout.seconds == 45
    # The leg rings in its own room: the answer check plays its own ringback.
    assert req.room_name == f"{ctx.room.name}-human-{CALL_ID}-1"
    assert req.play_dialtone is False


async def test_handover_ring_prompt_knows_a_phone_system_call(flow_check) -> None:
    """On a connected phone system call the prompt may name an extension
    caller: the bridge passes that on to the answer check."""
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    await make_agent_bridge(
        ctx,
        FakeBridgeSession(),  # type: ignore[arg-type]
        CALL_ID,
        state,
        caller_e164="201",
        caller_pbx=True,
    )(_ring_route())
    ((_leg, kw),) = flow_check["press_1"]
    assert kw["caller_e164"] == "201" and kw["pbx"] is True


async def test_handover_ring_press_1_connects(flow_check) -> None:
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(
        ctx,
        session,  # type: ignore[arg-type]
        CALL_ID,
        state,
        language="de",
        caller_e164="+14155550199",
    )(_ring_route())
    leg = f"human-{CALL_ID}-1"
    assert out.outcome == "answered" and state["connected"] is True
    ((checked, kw),) = flow_check["press_1"]
    assert checked == leg
    assert kw["caller_e164"] == "+14155550199" and kw["language"] == "de"
    assert kw["recording"] is False
    assert kw["pbx"] is False
    # Checked in its ring room, then moved into the caller's room.
    (move,) = [c.args[0] for c in ctx.api.room.move_participant.await_args_list]
    assert (move.identity, move.destination_room) == (leg, ctx.room.name)
    assert leg in ctx.room.remote_participants
    assert ctx.deleted_rooms == []
    ctx.api.room.remove_participant.assert_not_awaited()
    assert session.input.enabled == [False] and session.output.enabled == [False]


async def test_handover_ring_no_key_gives_caller_back(flow_check) -> None:
    flow_check["passes"] = False
    ctx = FakeJobContext()
    session = FakeBridgeSession()
    answered: list[int] = []

    async def _post(ring_ms: int) -> None:
        answered.append(ring_ms)

    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, session, CALL_ID, state)(  # type: ignore[arg-type]
        _ring_route(on_answered=_post)
    )
    assert out.outcome == "no_answer"
    # Hung up with its ring room; never in the caller's room.
    assert ctx.deleted_rooms == [f"{ctx.room.name}-human-{CALL_ID}-1"]
    ctx.api.room.move_participant.assert_not_awaited()
    assert answered == []
    # The agent takes the caller back.
    assert session.input.enabled == [False, True]
    assert session.output.enabled == [False, True]
    assert state["human"] is None and state["connected"] is False


async def test_handover_ring_tells_the_person_the_call_is_recorded(
    flow_check, monkeypatch
) -> None:
    async def recorded(_call_id):
        return True

    monkeypatch.setattr(agent_mod, "is_recorded", recorded)
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    await make_agent_bridge(ctx, FakeBridgeSession(), CALL_ID, state)(  # type: ignore[arg-type]
        _ring_route()
    )
    ((_, kw),) = flow_check["press_1"]
    assert kw["recording"] is True


async def test_agent_own_contacts_keep_silence_check(flow_check) -> None:
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    watch, seen = _watch(True)
    out = await make_agent_bridge(
        ctx, FakeBridgeSession(), CALL_ID, state, watch=watch  # type: ignore[arg-type]
    )(BridgeRoute("+14155550120", "+14155550100", "ST_x", None, "Sam"))
    assert out.outcome == "answered"
    assert seen == [f"human-{CALL_ID}-1"] and flow_check["press_1"] == []
    req = ctx.api.sip.create_sip_participant.await_args.args[0]
    assert req.ringing_timeout.seconds == 30 and req.play_dialtone is False
    # No answer check: moved into the caller's room at pickup, then heard.
    assert req.room_name == ring_room.ring_room_name(
        ctx.room.name, req.participant_identity
    )
    ctx.api.room.move_participant.assert_awaited_once()


async def test_pbx_agent_still_hands_over_to_extension() -> None:
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    out = await make_agent_bridge(ctx, FakeBridgeSession(), CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("201", "+14155550100", "ST_pbx", None, "Front desk")
    )
    assert out.outcome == "answered"
    req = ctx.api.sip.create_sip_participant.await_args.args[0]
    assert req.sip_call_to == "201"
    # An extension has no country.
    assert not req.HasField("destination")


async def test_handover_dial_sets_destination_country() -> None:
    ctx = FakeJobContext()
    state: dict = {"human": None, "connected": False}
    await make_agent_bridge(ctx, FakeBridgeSession(), CALL_ID, state)(  # type: ignore[arg-type]
        BridgeRoute("+14155550120", "+14155550100", "ST_x", None, "Sam")
    )
    req = ctx.api.sip.create_sip_participant.await_args.args[0]
    assert req.destination.country == "US"


def test_late_leg_watch_outlasts_the_longest_ring() -> None:
    from hailhq.core.call_flows import RING_SECONDS

    assert agent_mod.LATE_LEG_WATCH_SECONDS == RING_SECONDS[1] + 10


# --- the call flow walk inside the job ----------------------------------------


def _ring_first_metadata() -> dict:
    return {
        "call_id": CALL_ID,
        "direction": "inbound",
        "flow_step": "ring",
        "flow": {
            "version": 1,
            "language": "en",
            "show_caller_number": True,
            "recording_enabled": False,
            "nodes": [
                {"key": "start", "kind": "start"},
                {"key": "ring", "kind": "ring", "targets": ["c"], "ring_seconds": 20},
                {"key": "desk", "kind": "agent", "agent_id": str(CALL_ID)},
            ],
            "edges": [["start", "next", "ring"], ["ring", "no_answer", "desk"]],
        },
    }


def test_walks_first_only_for_a_flow_that_starts_without_an_agent() -> None:
    md = _ring_first_metadata()
    assert agent_mod.walks_first(md) is True
    assert agent_mod.walks_first({**md, "flow_step": "desk"}) is False
    assert agent_mod.walks_first({"call_id": CALL_ID}) is False
    assert agent_mod.walks_first({**md, "flow_step": "gone"}) is False


@pytest.fixture()
def walk_job(monkeypatch):
    """_walk_flow's outside world: the walk itself, the call row and the
    legs, recorded."""
    from hailhq.core.config import settings
    from hailhq.voicebot.leg_tracker import LegTracker

    monkeypatch.setattr(settings, "hail_internal_secret", "")
    seen: dict[str, list] = {"ended": [], "legs": [], "finished": [], "stopped": []}
    walk_result: dict[str, Any] = {"metadata": None, "recording": False}

    async def on_end(_call_id, _room, **kw):
        seen["ended"].append(kw)

    async def record_legs(_call_id, legs):
        seen["legs"].append(legs)

    async def finish(_state, call_id):
        seen["finished"].append(call_id)

    async def stop(call_id, _api, _room):
        seen["stopped"].append(call_id)

    async def walk(_ctx, _md, state, *, captured, **_kw):
        captured["status"] = "no_answer"
        captured["end_reason"] = "user_unavailable"
        if walk_result["recording"]:
            _kw["answered"].set()
            if walk_result.get("told"):
                recording_told(state).set()
            done = asyncio.get_running_loop().create_future()
            # The in-process recorder, or None (LiveKit Egress).
            done.set_result(walk_result.get("recorder"))
            state["recording_task"] = done
        return walk_result["metadata"]

    monkeypatch.setattr(agent_mod, "on_call_end", on_end)
    monkeypatch.setattr(agent_mod, "record_call_legs", record_legs)
    monkeypatch.setattr(agent_mod, "finish_forward", finish)
    monkeypatch.setattr(agent_mod, "stop_recording", stop)
    monkeypatch.setattr(agent_mod, "walk_until_agent", walk)
    monkeypatch.setattr(agent_mod, "flush_telemetry", lambda: None)

    ctx = FakeJobContext()
    callbacks: list = []
    ctx.add_shutdown_callback = callbacks.append  # type: ignore[attr-defined]
    ctx.proc = SimpleNamespace(userdata={})  # type: ignore[attr-defined]
    state: dict[str, Any] = {}
    captured: dict[str, Any] = {"status": None, "end_reason": None}

    async def run():
        return await agent_mod._walk_flow(
            ctx,  # type: ignore[arg-type]
            _ring_first_metadata(),
            state,
            captured,
            LegTracker(True, lambda _i: False),
            answer_event=asyncio.Event(),
            sip_answered=asyncio.Event(),
            answer_tasks=set(),
            telemetry_span=None,
            settlement_registered=[False],
        )

    return SimpleNamespace(
        run=run, callbacks=callbacks, seen=seen, state=state, result=walk_result
    )


async def test_walk_shutdown_ends_and_bills_the_call(walk_job) -> None:
    assert await walk_job.run() is None
    (shutdown,) = walk_job.callbacks
    await shutdown()
    assert walk_job.seen["ended"] == [
        {
            "status_override": "no_answer",
            "end_reason_override": "user_unavailable",
            "failure_code": None,
            "ended_at": None,
        }
    ]
    assert len(walk_job.seen["legs"]) == 1
    assert walk_job.seen["finished"] == [CALL_ID]
    # Nothing was recorded: no recording to stop.
    assert walk_job.seen["stopped"] == []


async def test_walk_shutdown_stops_the_egress_it_started(walk_job, monkeypatch) -> None:
    monkeypatch.setattr(agent_mod.call_recording, "RECORDED_BY", "livekit")
    walk_job.result.update(recording=True, told=True)
    await walk_job.run()
    await walk_job.callbacks[0]()
    assert walk_job.seen["stopped"] == [CALL_ID]
    assert len(walk_job.seen["ended"]) == 1


async def test_walk_shutdown_saves_the_recording_it_started(
    walk_job, monkeypatch
) -> None:
    """The flow recorded the call and no agent took it over: the capture
    stops when the shutdown begins, and the file is saved after the call
    row is written."""
    monkeypatch.setattr(agent_mod.call_recording, "RECORDED_BY", "hail")
    events: list[str] = []

    class Recorder:
        def stop_capture(self) -> None:
            events.append(f"stop_capture:{len(walk_job.seen['ended'])}")

        async def finish(self, *, told: bool) -> None:
            events.append(f"finish:{len(walk_job.seen['ended'])}")

    walk_job.result["recording"] = True
    walk_job.result["recorder"] = Recorder()
    await walk_job.run()
    await walk_job.callbacks[0]()
    assert events[0] == "stop_capture:0"
    assert events[-1] == "finish:1"
    assert walk_job.seen["stopped"] == []


async def test_walk_shutdown_stops_the_capture_before_its_cleanup(
    walk_job, monkeypatch
) -> None:
    """The recording ends with the call: its capture stops before the walk
    is cancelled and waited on."""
    monkeypatch.setattr(agent_mod.call_recording, "RECORDED_BY", "hail")
    events: list[str] = []

    class Recorder:
        def stop_capture(self) -> None:
            events.append("stop_capture")

        async def finish(self, *, told: bool) -> None:
            events.append("finish")

    walk_job.result["recording"] = True
    walk_job.result["recorder"] = Recorder()
    await walk_job.run()

    async def ringing() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # the ring hangs up its legs
            events.append("walk_ended")
            raise

    walk_job.state["walk_task"] = asyncio.ensure_future(ringing())
    await asyncio.sleep(0)
    await walk_job.callbacks[0]()
    assert events.index("stop_capture") < events.index("walk_ended")
    assert events[-1] == "finish"


async def test_walk_shutdown_does_nothing_once_the_agent_started(walk_job) -> None:
    walk_job.result["metadata"] = {"agent_id": "x"}
    assert await walk_job.run() == {"agent_id": "x"}
    # The agent path sets it when it registers its own shutdown.
    walk_job.state["agent_started"] = True
    await walk_job.callbacks[0]()
    assert walk_job.seen["ended"] == [] and walk_job.seen["legs"] == []


def test_welcome_call_dispatch_opens_with_hails_ai_line() -> None:
    """The API's welcome call dispatch, as the voicebot reads it: the AI line
    names Hail and is said alone, so the model generates the opening in the
    call's language; the welcome instructions and no tools reach the call."""
    call_id = uuid4()
    raw = json.dumps(
        welcome_dispatch_metadata(
            call_id=call_id,
            welcome_call_id=uuid4(),
            organization_id=uuid4(),
            from_e164="+14155550100",
            to_e164="+14155550123",
            prompt=welcome_call_instructions("Sam", "support@example.com"),
        )
    )
    metadata = parse_metadata(raw)
    assert metadata["call_id"] == call_id
    assert metadata["tools"] == []
    assert "Hi Sam" in metadata["system_prompt"]
    # Run on Hail's models, never the workspace's own endpoint or keys.
    assert hail_pays(metadata)
    assert opening_parts(metadata, "en") == [("Hi, I'm an AI calling for Hail.", True)]
    assert not blends_greeting(metadata, "en")


def test_a_forward_leg_still_moving_in_does_not_end_the_call() -> None:
    """A refused move that landed is taken out again: that is not the
    forwarded person hanging up."""
    ctx = FakeJobContext()
    leg = forward_identity(CALL_ID, 1)
    state: dict = {"forward": {"bridged": leg, "moving": leg, "open": {leg}}}
    captured: dict = {"status": None, "end_reason": None}
    handle_sip_disconnect(
        ctx,  # type: ignore[arg-type]
        FakeParticipant(leg, rtc.DisconnectReason.CLIENT_INITIATED),
        captured,
        state,
        CALL_ID,
    )
    assert ctx.shutdown_calls == []


def test_a_trial_call_gets_no_extend_call() -> None:
    """A free trial call keeps the trial's length: the voicebot leaves
    extend_call out; other calls keep it."""
    tools = [
        SimpleNamespace(info=SimpleNamespace(name=n))
        for n in ("end_call", "extend_call")
    ]

    def names(ts: list) -> list[str]:
        return [t.info.name for t in ts]

    assert names(without_trial_extend(tools, {"call_trial": True})) == ["end_call"]
    assert names(without_trial_extend(tools, {SAMPLE_STEP_META: "agent"})) == [
        "end_call"
    ]
    assert names(without_trial_extend(tools, {})) == ["end_call", "extend_call"]


async def test_a_sample_call_never_looks_up_who_is_on_the_line(monkeypatch):
    """The sample of a new user's setup: the person on the line is the
    workspace's own member, playing a caller (or hearing a sample caller).
    The agent must treat them as a stranger: no name, no setup help."""

    async def known(_call_id):
        return (
            DirectoryEntry(name="Sam", has_email=True, has_phone=True, source="member"),
            True,
        )

    monkeypatch.setattr(agent_mod, "line_party", known)
    for step in ("agent", "passed", "caller"):
        meta = {SAMPLE_STEP_META: step}
        assert await agent_mod.party_on_line(UUID(int=1), meta) == (None, False)
    entry, member = await agent_mod.party_on_line(UUID(int=1), {})
    assert entry.name == "Sam" and member is True


def test_a_sample_agent_step_gets_the_inbound_instructions():
    from hailhq.core.prompts import VOICE_PREAMBLE_INBOUND

    meta = {"direction": "outbound", SAMPLE_STEP_META: "agent"}
    text = agent_mod.build_instructions(
        "Answer for Northgate Dental.", agent_mod.instructions_direction(meta)
    )
    assert text.startswith(VOICE_PREAMBLE_INBOUND[:200])
    plain = agent_mod.instructions_direction({"direction": "outbound"})
    assert plain == "outbound"


async def test_a_sample_agent_step_is_told_to_save_a_do_not_call_request(
    monkeypatch,
):
    """The agent step of a sample is framed as a call the business answers,
    yet it can save a do-not-call request: its instructions name the tool,
    not the pass-it-on fallback of calls Hail answers."""
    from hailhq.core.config import settings
    from hailhq.core.welcome_calls import dispatch_metadata
    from hailhq.voicebot.tools import build_agent_tools

    monkeypatch.setattr(settings, "hail_internal_secret", "test-secret")
    meta = dispatch_metadata(
        call_id=uuid4(),
        welcome_call_id=uuid4(),
        organization_id=uuid4(),
        from_e164="+14155550100",
        to_e164="+14155550123",
        prompt="Answer for Northgate Dental.",
        step="agent",
    )
    tools, api = await build_agent_tools(
        meta, call_id=uuid4(), hangup=None, send_dtmf=None
    )
    try:
        names = [t.info.name for t in tools]
        text = agent_mod.build_instructions(
            meta["system_prompt"],
            agent_mod.instructions_direction(meta),
            tool_names=names,
        )
        assert "use opt_out_of_calls right away" in text
        assert "say you will pass that on" not in text
    finally:
        if api is not None:
            await api.aclose()


def test_a_sample_agent_step_opens_like_a_call_to_the_business() -> None:
    """The person hears the opening a caller of the business hears, not
    the line of a call the agent places."""
    meta = welcome_dispatch_metadata(
        call_id=uuid4(),
        welcome_call_id=uuid4(),
        organization_id=uuid4(),
        from_e164="+14155550100",
        to_e164="+14155550123",
        prompt="Answer for Northgate Dental.",
        step="agent",
        first_message="Northgate Dental, how can I help?",
        org_name="Northgate Dental",
    )
    parts = opening_parts(meta, "en")
    assert parts and "calling for" not in " ".join(p for p, _ in parts)
    assert not blends_greeting(meta, "en")


async def test_an_event_that_arrives_after_the_clear_keeps_no_words(
    async_session: AsyncSession,
) -> None:
    """A call can be ended for its worker and cleared while the worker
    still holds a turn to write: the row is stored, without what was said."""
    call_id = await _make_call_row(async_session)
    await agent_mod.write_call_event(call_id, "user_turn", {"text": "before"})
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            status="completed",
            end_reason="normal_hangup",
            ended_at=datetime.now(timezone.utc),
            metadata_={TRANSCRIPT_ERASED_META: "2030-01-01T00:00:00+00:00"},
        )
    )
    await async_session.commit()
    await agent_mod.write_call_event(call_id, "user_turn", {"text": "My name is Sam"})
    await agent_mod.write_call_event(call_id, "state_change", {"to": "completed"})
    rows = (
        await async_session.execute(
            select(CallEvent.kind, CallEvent.payload)
            .where(CallEvent.call_id == call_id)
            .order_by(CallEvent.occurred_at, CallEvent.id)
        )
    ).all()
    assert [tuple(row) for row in rows] == [
        ("user_turn", {"text": "before"}),
        ("user_turn", {}),
        ("state_change", {"to": "completed"}),
    ]
