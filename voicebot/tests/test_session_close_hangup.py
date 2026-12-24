"""A session that closes by itself never leaves the phone leg on a silent
line: the agent says one line in the house voice and hangs up."""

from __future__ import annotations

import asyncio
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

    async def _line(_ctx, line, language, seconds) -> None:
        done.append(("line", line, language))

    async def _drop(_ctx, bridge_state, _call_id) -> None:
        bridge_state["ending"] = True
        done.append("room dropped")

    monkeypatch.setattr(agent_mod, "say_fixed_line", _line)
    monkeypatch.setattr(agent_mod, "_drop_call_room", _drop)
    # A phone leg joined and is still in the room.
    monkeypatch.setattr(LegTracker, "any_up", lambda self: True)
    return done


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


async def test_people_on_a_handover_keep_talking_when_the_session_closes(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending
) -> None:
    monkeypatch.setattr(agent_mod, "handover_leg_open", lambda _state: True)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    assert ending == []
    assert ctx.shutdown_calls == []


async def test_no_hang_up_when_no_phone_leg_is_up(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ending
) -> None:
    monkeypatch.setattr(LegTracker, "any_up", lambda self: False)
    _call_id, ctx, session = await _drive_entrypoint(
        async_session, monkeypatch, llm_block=None, org_llm_configured=False
    )
    await _close(session, CloseReason.ERROR)
    assert ending == []
    assert ctx.shutdown_calls == []
