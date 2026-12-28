"""A session that closes by itself never leaves the phone leg on a silent
line: the agent says one line in the house voice and hangs up."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any

import pytest
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot.leg_tracker import LegTracker
from hailhq.voicebot.spoken_lines import SPOKEN_LINES
from livekit.agents.voice.events import CloseReason
from sqlalchemy.ext.asyncio import AsyncSession

from .test_agent_byo_giveup import _drive_entrypoint


@pytest.fixture
def ending(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What the hang-up did, in order: the line said, then the room dropped."""
    done: list[Any] = []

    real = inspect.signature(agent_mod.say_fixed_line)

    async def _line(*args: Any, **kwargs: Any) -> None:
        # Called as the real one takes it: a changed signature fails here.
        bound = real.bind(*args, **kwargs).arguments
        done.append(("line", bound["line"], bound["language"]))

    async def _drop(_ctx, bridge_state, _call_id) -> None:
        bridge_state["ending"] = True
        done.append("room dropped")

    monkeypatch.setattr(agent_mod, "say_fixed_line", _line)
    monkeypatch.setattr(agent_mod, "_drop_call_room", _drop)
    # A phone leg joined and is still in the room.
    monkeypatch.setattr(LegTracker, "any_up", lambda self: True)
    return done


def _bridge_state(session) -> dict[str, Any]:
    """The call's bridge_state, as the close handler sees it."""
    (handler,) = [
        h for h in session.handlers["close"] if h.__name__ == "_hang_up_after_close"
    ]
    cells = dict(zip(handler.__code__.co_freevars, handler.__closure__, strict=True))
    return cells["bridge_state"].cell_contents


async def _close(session, reason: CloseReason) -> None:
    session.emit("close", SimpleNamespace(reason=reason, error=None))
    for _ in range(10):
        await asyncio.sleep(0)


async def test_an_error_that_closes_the_session_ends_the_call(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    assert ending == [("line", SPOKEN_LINES["en"].llm_failure, None), "room dropped"]
    assert ctx.shutdown_calls == ["error"]


async def test_another_close_reason_hangs_up_without_a_line(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.TASK_COMPLETED)
    assert ending == ["room dropped"]
    assert ctx.shutdown_calls == ["task_completed"]


@pytest.mark.parametrize(
    "reason", [CloseReason.JOB_SHUTDOWN, CloseReason.PARTICIPANT_DISCONNECTED]
)
async def test_a_close_that_a_shutdown_already_handles_does_nothing(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending, reason
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, reason)
    assert ending == []
    assert ctx.shutdown_calls == []


@pytest.fixture
def ring(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """A contact's phone that rings until the test says otherwise."""
    state = {"open": True}
    monkeypatch.setattr(agent_mod, "contact_may_join", lambda _s: state["open"])
    monkeypatch.setattr(agent_mod, "SESSION_CLOSED_RING_CHECK_SECONDS", 0)
    return state


async def test_people_on_a_handover_keep_talking_when_the_session_closes(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending, ring
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    assert ending == []
    # The contact answers while the call waits on the ring.
    session_bridge = _bridge_state(session)
    session_bridge["connected"] = True
    ring["open"] = False
    for _ in range(10):
        await asyncio.sleep(0)
    assert ending == []
    assert ctx.shutdown_calls == []
    # The contact hangs up: the leg handler ends the call, not this wait.
    session_bridge["ending"] = True
    for _ in range(10):
        await asyncio.sleep(0)
    assert ending == []


async def test_a_pick_up_handed_back_after_a_closed_session_ends_the_call(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending, ring
) -> None:
    """A pick-up whose answer check fails gives the caller back to the
    closed session: the call still hangs up."""
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    session_bridge = _bridge_state(session)
    session_bridge["picked_up"] = True
    await _close(session, CloseReason.ERROR)
    assert ending == []  # the answer check still runs
    session_bridge.pop("picked_up")
    ring["open"] = False
    for _ in range(10):
        await asyncio.sleep(0)
    assert ending == [("line", SPOKEN_LINES["en"].llm_failure, None), "room dropped"]
    assert ctx.shutdown_calls == ["error"]


async def test_a_ring_nobody_answers_ends_the_call_after_a_closed_session(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending, ring
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    assert ending == []  # still ringing
    ring["open"] = False
    for _ in range(10):
        await asyncio.sleep(0)
    assert ending == [("line", SPOKEN_LINES["en"].llm_failure, None), "room dropped"]
    assert ctx.shutdown_calls == ["error"]


@pytest.mark.parametrize("flag", ["soft_cap_fired", "llm_giveup_fired"])
async def test_a_goodbye_that_fires_during_the_ring_wait_is_left_alone(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending, ring, flag
) -> None:
    """A time limit or model give-up that fires while the call waits on a
    ring hangs up by itself: the wait does not say its line or hang up too."""
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    _bridge_state(session)[flag] = True
    ring["open"] = False
    for _ in range(10):
        await asyncio.sleep(0)
    assert ending == []
    assert ctx.shutdown_calls == []


@pytest.mark.parametrize("flag", ["soft_cap_fired", "llm_giveup_fired", "ending"])
async def test_a_goodbye_already_hanging_up_is_left_alone(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending, flag
) -> None:
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    _bridge_state(session)[flag] = True
    await _close(session, CloseReason.ERROR)
    assert ending == []
    assert ctx.shutdown_calls == []


async def test_a_call_still_dialing_ends_without_a_line(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending
) -> None:
    """No phone leg is up yet: nobody would hear the line, and dropping the
    room stops the dial, so nobody answers into a silent call."""
    monkeypatch.setattr(LegTracker, "any_up", lambda self: False)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    for _ in range(10):
        await asyncio.sleep(0)
    assert ending == ["room dropped"]
    assert ctx.shutdown_calls == ["error"]


def test_a_closed_ring_room_never_keeps_the_call_waiting() -> None:
    """A ring room that is closed but still listed (watched for a late
    pickup, or its delete tried again) only hangs that leg up."""
    state: dict[str, Any] = {"human": None}
    ringing = SimpleNamespace(closed=False)
    state["ring_rooms"] = {"human-1": ringing}
    assert agent_mod.contact_may_join(state)
    ringing.closed = True
    assert not agent_mod.contact_may_join(state)
    state["human"] = "human-2"
    assert agent_mod.contact_may_join(state)


async def test_a_closing_line_that_fails_still_ends_the_call(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending
) -> None:
    async def _broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("voice down")

    monkeypatch.setattr(agent_mod, "say_fixed_line", _broken)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    assert ending == ["room dropped"]
    assert ctx.shutdown_calls == ["error"]
