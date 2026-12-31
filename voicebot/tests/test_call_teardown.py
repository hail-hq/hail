"""The duration ceiling must survive stalled speech and room API failures."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from hailhq.core.browser_calls import browser_identity
from hailhq.core.call_allowance import SAFETY_SECONDS
from hailhq.voicebot import agent, sip_legs
from livekit import rtc
from livekit.api import ServerError

from ._fakes import FakeAnnouncingSession, FakeJobContext

CALL_ID = UUID("11111111-2222-3333-4444-555555555555")


@pytest.mark.parametrize(
    "failure", ["transient", "missing", "stalled", "fallback", "exhausted", "browser"]
)
async def test_room_teardown_observes_api_outcome(monkeypatch, caplog, failure):
    ctx = FakeJobContext()
    monkeypatch.setattr(sip_legs, "ROOM_DELETE_TIMEOUT_SECONDS", 0.01)
    unavailable = ServerError("unavailable", "room service unavailable", status=503)
    if failure == "transient":
        delete = AsyncMock(side_effect=[unavailable, None])
    elif failure == "missing":
        delete = AsyncMock(side_effect=ServerError("not_found", "gone", status=404))
    elif failure == "stalled":

        async def stall(_request):
            await asyncio.Event().wait()

        delete = AsyncMock(side_effect=stall)
    else:
        delete = AsyncMock(side_effect=unavailable)
    ctx.api.room.delete_room = delete
    if failure in ("fallback", "exhausted"):
        ctx.room.remote_participants = {
            "caller": SimpleNamespace(
                identity="caller", kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP
            ),
            "human": SimpleNamespace(
                identity="human", kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP
            ),
            "observer": SimpleNamespace(
                identity="observer", kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
            ),
        }
    if failure == "exhausted":
        ctx.api.room.remove_participant.side_effect = unavailable

    if failure == "browser":
        person = browser_identity(CALL_ID)
        ctx.room.remote_participants = {
            person: SimpleNamespace(
                identity=person, kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
            )
        }

    # The outer deadline makes an unbounded implementation fail promptly.
    result = await asyncio.wait_for(sip_legs.drop_room(ctx, CALL_ID), timeout=0.5)

    expected_attempts = {"transient": 2, "missing": 1}.get(failure, 3)
    assert delete.await_count == expected_attempts
    assert all(c.args[0].room == ctx.room.name for c in delete.await_args_list)
    assert result is (failure in ("transient", "missing", "fallback", "browser"))
    removed = [c.args[0] for c in ctx.api.room.remove_participant.await_args_list]
    assert {r.identity for r in removed} == (
        {"caller", "human"}
        if failure in ("fallback", "exhausted")
        else {browser_identity(CALL_ID)} if failure == "browser" else set()
    )
    assert all(r.room == ctx.room.name for r in removed)
    if failure == "exhausted":
        assert "could not disconnect" in caplog.text


async def test_stalled_soft_cap_goodbye_cannot_keep_phone_connected(monkeypatch):
    ctx = FakeJobContext()
    ctx.api.room.delete_room = AsyncMock()
    monkeypatch.setattr(agent, "_SOFT_CAP_ANNOUNCEMENT_SECONDS", 0.01, raising=False)

    class Session(FakeAnnouncingSession):
        def say(self, *args, **kwargs):
            super().say(*args, **kwargs)
            return SimpleNamespace(
                wait_for_playout=AsyncMock(side_effect=asyncio.Event().wait)
            )

    await asyncio.wait_for(
        agent.soft_cap_announce_and_hangup(ctx, Session(), CALL_ID, delay_seconds=0),
        timeout=0.5,
    )
    ctx.api.room.delete_room.assert_awaited_once()
    assert ctx.shutdown_calls == ["soft_cap_reached"]


async def test_shutdown_joins_teardown_after_cancelling_cap():
    ctx = FakeJobContext()
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    state = {"human": None, "connected": False}

    async def delete(_request):
        entered.set()
        await release.wait()
        finished.set()

    ctx.api.room.delete_room = AsyncMock(side_effect=delete)
    cap = asyncio.create_task(
        agent.soft_cap_announce_and_hangup(
            ctx,
            FakeAnnouncingSession(),
            CALL_ID,
            delay_seconds=0,
            bridge_state=state,
        )
    )
    join = None
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        # Room disconnection starts SDK shutdown before the HTTP response.
        cap.cancel()
        await asyncio.gather(cap, return_exceptions=True)
        join = asyncio.create_task(agent.drop_handover_leg(ctx, state, CALL_ID))
        await asyncio.sleep(0)
        assert not join.done()
        release.set()
        await asyncio.wait_for(join, 0.5)
        assert finished.is_set()
        ctx.api.room.delete_room.assert_awaited_once()
    finally:
        release.set()
        cap.cancel()
        await asyncio.gather(cap, return_exceptions=True)
        if join is not None:
            await asyncio.gather(join, return_exceptions=True)


@pytest.mark.parametrize("who", ["caller", "human", "failed_bridge"])
async def test_other_end_paths_share_teardown_with_shutdown(who):
    ctx = FakeJobContext()
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    state = {"human": f"human-{CALL_ID}-1", "connected": True}

    async def delete(_request):
        entered.set()
        await release.wait()
        finished.set()

    ctx.api.room.delete_room = AsyncMock(side_effect=delete)
    ending = None
    join = None
    try:
        if who == "failed_bridge":
            state["connected"] = False
            ctx.room.remote_participants[state["human"]] = SimpleNamespace(
                identity=state["human"], kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP
            )
            ctx.api.room.remove_participant.side_effect = RuntimeError("remove failed")
            ending = asyncio.create_task(
                agent._remove_or_end(ctx, state, state["human"], CALL_ID)
            )
        else:
            agent.handle_sip_disconnect(
                ctx,
                SimpleNamespace(
                    identity=state["human"] if who == "human" else "caller",
                    kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
                    disconnect_reason=rtc.DisconnectReason.CLIENT_INITIATED,
                ),
                {"status": None, "end_reason": None},
                state,
                CALL_ID,
            )
        await asyncio.wait_for(entered.wait(), 0.5)
        if ending is not None:
            ending.cancel()
            await asyncio.gather(ending, return_exceptions=True)
        join = asyncio.create_task(agent.drop_handover_leg(ctx, state, CALL_ID))
        await asyncio.sleep(0)
        assert not join.done()
        release.set()
        await asyncio.wait_for(join, 0.5)
        assert finished.is_set()
        assert state["room_disconnected"] is True
        ctx.api.room.delete_room.assert_awaited_once()
    finally:
        release.set()
        if ending is not None:
            ending.cancel()
            await asyncio.gather(ending, return_exceptions=True)
        if join is not None:
            await asyncio.gather(join, return_exceptions=True)


def test_goodbye_and_teardown_fit_the_paid_safety_time():
    assert (
        agent._SOFT_CAP_ANNOUNCEMENT_SECONDS + agent._SOFT_CAP_TEARDOWN_RESERVE_SECONDS
        == SAFETY_SECONDS
    )
    # One full delete try and the phone leg removal fit in the reserve.
    assert agent._SOFT_CAP_TEARDOWN_RESERVE_SECONDS >= (
        sip_legs.ROOM_DELETE_TIMEOUT_SECONDS + sip_legs.SIP_REMOVE_RESERVE_SECONDS
    )


async def test_teardown_under_deadline_ends_on_time(monkeypatch):
    ctx = FakeJobContext()
    monkeypatch.setattr(sip_legs, "SIP_REMOVE_RESERVE_SECONDS", 0.05)

    async def stall(_request):
        await asyncio.Event().wait()

    ctx.api.room.delete_room = AsyncMock(side_effect=stall)
    ctx.api.room.remove_participant.side_effect = stall
    ctx.room.remote_participants = {
        "caller": SimpleNamespace(
            identity="caller", kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        )
    }
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await asyncio.wait_for(
        sip_legs.drop_room(ctx, CALL_ID, deadline=start + 0.2), timeout=1.0
    )
    assert result is False
    assert loop.time() - start < 0.3
    ctx.api.room.remove_participant.assert_awaited_once()


async def test_shutdown_during_goodbye_still_drops_the_room():
    """A shutdown that cancels the cap mid-goodbye must not leave the caller
    on a silent line, even with no handover leg."""
    ctx = FakeJobContext()
    ctx.api.room.delete_room = AsyncMock()
    state: dict = {"human": None, "connected": False}
    speaking = asyncio.Event()

    class Session(FakeAnnouncingSession):
        def say(self, *args, **kwargs):
            super().say(*args, **kwargs)
            speaking.set()
            return SimpleNamespace(
                wait_for_playout=AsyncMock(side_effect=asyncio.Event().wait)
            )

    cap = asyncio.create_task(
        agent.soft_cap_announce_and_hangup(
            ctx, Session(), CALL_ID, delay_seconds=0, bridge_state=state
        )
    )
    await asyncio.wait_for(speaking.wait(), 0.5)
    cap.cancel()
    await asyncio.gather(cap, return_exceptions=True)
    ctx.api.room.delete_room.assert_not_awaited()

    await asyncio.wait_for(agent.drop_handover_leg(ctx, state, CALL_ID), 0.5)
    ctx.api.room.delete_room.assert_awaited_once()
    assert "teardown_deadline" in state


@pytest.mark.parametrize("phone_leg_up", [True, False])
async def test_shutdown_drops_room_while_a_phone_leg_is_up(phone_leg_up):
    """Exits that only call ctx.shutdown() (worker shutdown, a provider
    error) still hang up a phone leg the leg tracker saw join and not leave."""
    ctx = FakeJobContext()
    ctx.api.room.delete_room = AsyncMock()
    state: dict = {"human": None, "connected": False}
    await agent.drop_handover_leg(
        ctx, state, CALL_ID, phone_leg_up=lambda: phone_leg_up
    )
    assert ctx.api.room.delete_room.await_count == (1 if phone_leg_up else 0)


async def test_teardown_past_deadline_still_tries_once():
    ctx = FakeJobContext()
    ctx.api.room.delete_room = AsyncMock()
    loop = asyncio.get_running_loop()
    assert await sip_legs.drop_room(ctx, CALL_ID, deadline=loop.time() - 1) is True
    ctx.api.room.delete_room.assert_awaited_once()


async def test_teardown_near_deadline_gets_one_real_try(monkeypatch):
    """A shutdown just before the deadline still gives the delete a full
    reserve, not the few milliseconds left."""
    ctx = FakeJobContext()
    monkeypatch.setattr(sip_legs, "SIP_REMOVE_RESERVE_SECONDS", 0.1)

    async def slow(_request):
        await asyncio.sleep(0.05)

    ctx.api.room.delete_room = AsyncMock(side_effect=slow)
    loop = asyncio.get_running_loop()
    assert await sip_legs.drop_room(ctx, CALL_ID, deadline=loop.time() + 0.11) is True
    ctx.api.room.delete_room.assert_awaited_once()


@pytest.mark.parametrize("first_ok", [True, False])
async def test_shutdown_retries_a_teardown_that_failed(monkeypatch, first_ok):
    """A teardown that could not confirm the hang-up (the time limit's,
    say) gets one more bounded try at shutdown; a confirmed one does not."""
    ctx = FakeJobContext()
    results = iter([first_ok, True])
    calls = []

    async def drop(_ctx, _call_id, deadline=None):
        calls.append(deadline)
        return next(results)

    monkeypatch.setattr(sip_legs, "drop_room", drop)
    state: dict = {"human": None, "connected": False, "teardown_deadline": 1.0}
    await agent._drop_call_room(ctx, state, CALL_ID)
    hung_up_at = state["ended_at"]
    before = asyncio.get_running_loop().time()
    await agent.drop_handover_leg(ctx, state, CALL_ID, phone_leg_up=lambda: True)
    after = asyncio.get_running_loop().time()
    assert calls[0] == 1.0
    if first_ok:
        assert len(calls) == 1
    else:
        # The retry is bounded so the finalizer still runs in the
        # shutdown timeout.
        assert len(calls) == 2
        budget = agent._SHUTDOWN_TEARDOWN_SECONDS
        assert before + budget <= calls[1] <= after + budget
    assert state["room_disconnected"] is True
    # The retry does not move the end of the call, nor its billed time.
    assert state["ended_at"] is hung_up_at


async def test_shutdown_skips_teardown_retry_with_no_leg_up(monkeypatch):
    """No phone or contact leg up: nobody is on a silent line, so shutdown
    spends no time on a second teardown."""
    ctx = FakeJobContext()
    calls = []

    async def drop(_ctx, _call_id, deadline=None):
        calls.append(deadline)
        return False

    monkeypatch.setattr(sip_legs, "drop_room", drop)
    state: dict = {"human": None, "connected": False, "teardown_deadline": 1.0}
    await agent._drop_call_room(ctx, state, CALL_ID)
    await agent.drop_handover_leg(ctx, state, CALL_ID, phone_leg_up=lambda: False)
    assert calls == [1.0]


async def test_shutdown_teardown_fits_its_budget(monkeypatch):
    """A failing room API cannot hold shutdown past its teardown budget, so
    the leg records and the usage write still run in LiveKit's shutdown
    timeout."""
    ctx = FakeJobContext()
    monkeypatch.setattr(agent, "_SHUTDOWN_TEARDOWN_SECONDS", 0.2)

    async def stall(_ctx, _call_id, deadline=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(sip_legs, "drop_room", stall)
    state: dict = {"human": None, "connected": False}
    sip_legs.start_room_teardown(ctx, state, CALL_ID)
    loop = asyncio.get_running_loop()
    start = loop.time()
    await asyncio.wait_for(
        agent.drop_handover_leg(ctx, state, CALL_ID, phone_leg_up=lambda: True),
        timeout=1.0,
    )
    assert loop.time() - start < 0.4
    state["room_delete_task"].cancel()
    await asyncio.gather(state["room_delete_task"], return_exceptions=True)


async def test_shutdown_skips_retry_when_legs_left_during_join(monkeypatch):
    ctx = FakeJobContext()
    calls = []
    up = {"value": True}

    async def drop(_ctx, _call_id, deadline=None):
        calls.append(deadline)
        up["value"] = False  # the legs leave while the first try runs
        return False

    monkeypatch.setattr(sip_legs, "drop_room", drop)
    state: dict = {"human": None, "connected": False}
    sip_legs.start_room_teardown(ctx, state, CALL_ID)
    await agent.drop_handover_leg(ctx, state, CALL_ID, phone_leg_up=lambda: up["value"])
    assert len(calls) == 1


async def test_finish_room_teardown_waits_for_a_late_teardown(monkeypatch):
    """A teardown that outlived the shutdown join still gets to end before
    the job process exits."""
    ctx = FakeJobContext()
    monkeypatch.setattr(agent, "_SHUTDOWN_TEARDOWN_SECONDS", 0.2)
    release = asyncio.Event()

    async def slow(_ctx, _call_id, deadline=None):
        await release.wait()
        return True

    monkeypatch.setattr(sip_legs, "drop_room", slow)
    state: dict = {"human": None, "connected": False}
    sip_legs.start_room_teardown(ctx, state, CALL_ID)
    await agent.drop_handover_leg(ctx, state, CALL_ID, phone_leg_up=lambda: True)
    assert not state["room_delete_task"].done()
    asyncio.get_running_loop().call_later(0.05, release.set)
    await agent.finish_room_teardown(state, CALL_ID)
    assert state["room_disconnected"] is True


async def test_finish_room_teardown_is_bounded(monkeypatch):
    ctx = FakeJobContext()
    monkeypatch.setattr(agent, "_SHUTDOWN_TEARDOWN_SECONDS", 0.1)

    async def stall(_ctx, _call_id, deadline=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(sip_legs, "drop_room", stall)
    state: dict = {"human": None, "connected": False}
    sip_legs.start_room_teardown(ctx, state, CALL_ID)
    await asyncio.wait_for(agent.finish_room_teardown(state, CALL_ID), timeout=1.0)
    state["room_delete_task"].cancel()
    await asyncio.gather(state["room_delete_task"], return_exceptions=True)


async def test_shutdown_skips_retry_with_no_time_left(monkeypatch):
    """The earlier teardown used up the budget: no second try, so the
    finalizer keeps its time."""
    ctx = FakeJobContext()
    monkeypatch.setattr(agent, "_SHUTDOWN_TEARDOWN_SECONDS", 0.3)
    calls = []

    async def drop(_ctx, _call_id, deadline=None):
        calls.append(deadline)
        await asyncio.sleep(0.2)
        return False

    monkeypatch.setattr(sip_legs, "drop_room", drop)
    state: dict = {"human": None, "connected": False}
    sip_legs.start_room_teardown(ctx, state, CALL_ID)
    await agent.drop_handover_leg(ctx, state, CALL_ID, phone_leg_up=lambda: True)
    assert len(calls) == 1
