"""The call's time limit: the soft-end note, extensions, and the hard end."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import pytest
from hailhq.core.agent_tools import extend_call
from hailhq.core.agent_tools.spec import ToolContext
from hailhq.core.call_limits import DEFAULT_CALL_LIMIT_SECONDS, EXTEND_MAX_TOTAL_SECONDS
from hailhq.core.config import settings as core_settings
from hailhq.voicebot import agent, call_time
from hailhq.voicebot.call_time import CallLimit, soft_end_note, warn_before_end
from hailhq.voicebot.spoken_lines import SPOKEN_LINES

from ._fakes import FakeAnnouncingSession, FakeJobContext

CALL_ID = UUID("11111111-2222-3333-4444-555555555555")


class QuietSession:
    """Records generate_reply calls; quiet unless told otherwise."""

    def __init__(self) -> None:
        self.user_state = "listening"
        self.agent_state = "listening"
        self.replies: list[str] = []

    def generate_reply(self, *, instructions: str) -> None:
        self.replies.append(instructions)


@pytest.fixture(autouse=True)
def fast_pause(monkeypatch):
    monkeypatch.setattr(call_time, "PAUSE_SECONDS", 0.02)
    monkeypatch.setattr(call_time, "_POLL_SECONDS", 0.01)
    monkeypatch.setattr(call_time, "SOFT_END_MIN_SECONDS", 0.0)


def _lead(monkeypatch, seconds: float) -> None:
    monkeypatch.setattr(
        call_time, "soft_end_lead_seconds", lambda limit, left=None: seconds
    )


async def _before_the_end(limit: CallLimit, condition) -> None:
    """Wait for ``condition()``; fail once the call's deadline passes. The
    note can only come between the lead and the deadline, so a test that
    looks at one fixed moment fails when a busy machine runs it late."""
    while not condition():
        assert limit.seconds_left() > 0, "the deadline passed first"
        await asyncio.sleep(0.01)


async def test_soft_end_note_fires_once_at_the_lead(monkeypatch):
    _lead(monkeypatch, 1)
    session = QuietSession()
    limit = CallLimit(2, {})
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    try:
        await asyncio.sleep(0.5)
        assert session.replies == []  # not before the lead
        await _before_the_end(limit, lambda: session.replies)
        assert "extend_call" in session.replies[0]
        await asyncio.sleep(0.2)
        assert len(session.replies) == 1  # once per deadline
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_soft_end_note_waits_for_a_pause(monkeypatch):
    _lead(monkeypatch, 5)
    session = QuietSession()
    session.user_state = "speaking"
    limit = CallLimit(6, {})
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    try:
        await asyncio.sleep(1.2)
        assert session.replies == []  # never talks over the other person
        session.user_state = "listening"
        await asyncio.sleep(0.2)
        assert len(session.replies) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_soft_end_note_rearms_after_an_extension(monkeypatch):
    _lead(monkeypatch, 1)
    session = QuietSession()
    limit = CallLimit(0, {})
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    try:
        limit.set_limit(2)
        await _before_the_end(limit, lambda: session.replies)
        limit.set_limit(3)
        await _before_the_end(limit, lambda: len(session.replies) == 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_soft_end_note_skipped_during_a_handover(monkeypatch):
    _lead(monkeypatch, 5)
    session = QuietSession()
    limit = CallLimit(1, {"connected": True})
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert session.replies == []


async def test_soft_end_note_sent_once_the_caller_is_given_back(monkeypatch):
    # A contact picked up during the lead, then the caller came back.
    _lead(monkeypatch, 5)
    session = QuietSession()
    state = {"picked_up": True}
    limit = CallLimit(6, state)
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    try:
        await asyncio.sleep(1.2)
        assert session.replies == []
        state.pop("picked_up")
        await asyncio.sleep(0.2)
        assert len(session.replies) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_soft_end_note_sent_after_a_leg_that_hangs_up_while_settling(
    monkeypatch,
):
    # The contact's line answered (connected, settling) and then hung up
    # within the settle check: the caller is back and still gets the note.
    _lead(monkeypatch, 5)
    session = QuietSession()
    state = {"picked_up": True, "connected": True, "settling": True}
    limit = CallLimit(6, state)
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    try:
        await asyncio.sleep(1.2)
        assert session.replies == []
        state.clear()
        await asyncio.sleep(0.2)
        assert len(session.replies) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_soft_end_note_not_sent_right_after_an_extension(monkeypatch):
    # The deadline moves while the note waits for a pause: the note waits
    # for the new deadline's lead instead of going in with old wording.
    _lead(monkeypatch, 5)
    session = QuietSession()
    session.user_state = "speaking"
    limit = CallLimit(6, {})
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    try:
        await asyncio.sleep(1.2)
        limit.set_limit(60)
        session.user_state = "listening"
        await asyncio.sleep(0.3)
        assert session.replies == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_soft_end_note_after_a_transfer_does_not_offer_more_time(monkeypatch):
    _lead(monkeypatch, 1)
    session = QuietSession()
    limit = CallLimit(2, {"attempt": 1})
    task = asyncio.create_task(
        warn_before_end(
            session, limit, CALL_ID, has_extend_tool=True, ready=lambda: True
        )
    )
    try:
        await _before_the_end(limit, lambda: session.replies)
        assert len(session.replies) == 1
        assert "extend_call" not in session.replies[0]
        assert "cannot be extended" in session.replies[0]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("left,offered", [(30, False), (60, True)])
async def test_extension_offered_only_with_a_minute_of_allowance(left, offered):
    limit = CallLimit(300, {})
    limit.set_limit(300 + EXTEND_MAX_TOTAL_SECONDS - left)
    assert limit.can_extend() is offered


async def test_hard_end_skipped_when_another_hang_up_is_ending_the_call():
    ctx = FakeJobContext()
    session = FakeAnnouncingSession()
    fired: list[bool] = []
    await asyncio.wait_for(
        agent.soft_cap_announce_and_hangup(
            ctx,
            session,
            CALL_ID,
            0,
            bridge_state={"ending": True},
            on_fire=lambda: fired.append(True),
        ),
        2,
    )
    assert fired == [] and session.say_calls == []


async def test_limit_counts_from_arm():
    limit = CallLimit(10, {})
    await asyncio.sleep(0.3)
    limit.arm()
    assert limit.seconds_left() > 9.9


def test_soft_end_note_without_the_tool_does_not_name_it():
    note = soft_end_note(100, can_extend=False)
    assert "extend_call" not in note
    assert "reference or case number" in note
    assert "2 minutes" in soft_end_note(110, can_extend=True)


async def test_call_limit_only_grows():
    limit = CallLimit(60, {})
    limit.set_limit(30)
    assert limit.limit_seconds == 60
    limit.set_limit(120)
    assert limit.limit_seconds == 120
    assert 119 < limit.seconds_left() <= 120
    assert limit.can_extend()
    limit.set_limit(60 + EXTEND_MAX_TOTAL_SECONDS)
    assert not limit.can_extend()


class FakeApi:
    def __init__(self, reply: dict) -> None:
        self.reply = reply
        self.posts: list[tuple[str, dict]] = []

    async def post(self, path: str, payload: dict) -> dict:
        self.posts.append((path, payload))
        return self.reply


async def _run_tool(limit, api, minutes=5):
    tctx = ToolContext(
        call_id=CALL_ID,
        organization_id=CALL_ID,
        api=api,
        hangup=None,
        send_dtmf=None,
        time_limit=limit,
    )
    return await extend_call.SPEC.execute(tctx, {"minutes": minutes})


async def test_extend_tool_moves_the_deadline_by_what_the_api_granted():
    limit = CallLimit(300, {})
    api = FakeApi({"ok": True, "max_duration_seconds": 480, "extend_left_seconds": 420})
    out = await _run_tool(limit, api, minutes=5)
    # Asks for an absolute limit, so a resent request cannot add twice.
    assert api.posts == [
        ("/internal/agent/extend-call", {"call_id": str(CALL_ID), "limit_seconds": 600})
    ]
    assert limit.limit_seconds == 480
    assert out.startswith("Added 3 minutes. The call now ends in about 8 minutes.")


@pytest.mark.parametrize("reason", ["max_total", "balance", "price_unknown"])
async def test_extend_tool_refusal_leaves_the_deadline(reason):
    limit = CallLimit(300, {})
    api = FakeApi({"ok": False, "reason": reason, "max_duration_seconds": 300})
    out = await _run_tool(limit, api)
    assert limit.limit_seconds == 300
    assert "ends in about 5 minutes" in out
    assert "credit" not in out and "balance" not in out


async def test_extend_tool_resend_after_a_capped_first_try_reports_the_time():
    # The first try added 2 minutes but its reply was lost; the resend is
    # refused because nothing more fits, yet the limit did grow.
    limit = CallLimit(300, {})
    api = FakeApi({"ok": False, "reason": "max_total", "max_duration_seconds": 420})
    out = await _run_tool(limit, api, minutes=5)
    assert limit.limit_seconds == 420
    assert out.startswith("Added 2 minutes.")


async def test_extend_tool_reports_the_end_when_the_goodbye_started_meanwhile():
    state: dict = {}
    limit = CallLimit(300, state)

    class SlowApi(FakeApi):
        async def post(self, path, payload):
            state["soft_cap_fired"] = True
            return await super().post(path, payload)

    api = SlowApi({"ok": True, "max_duration_seconds": 600, "extend_left_seconds": 0})
    assert await _run_tool(limit, api) == "The call is already ending."


@pytest.mark.parametrize(
    "state,expected",
    [
        ({"soft_cap_fired": True}, "already ending"),
        ({"connected": True}, "after a transfer"),
        ({"attempt": 1}, "after a transfer"),
    ],
)
async def test_extend_tool_refused_locally(state, expected):
    api = FakeApi({"ok": True})
    out = await _run_tool(CallLimit(300, state), api)
    assert expected in out
    assert api.posts == []


@pytest.mark.parametrize("minutes", [0, 11, "x", True, 2.5])
async def test_extend_tool_rejects_bad_minutes(minutes):
    api = FakeApi({"ok": True})
    out = await _run_tool(CallLimit(300, {}), api, minutes=minutes)
    assert "1 to 10" in out
    assert api.posts == []


async def test_hard_end_waits_for_the_extended_deadline_then_disconnects():
    ctx = FakeJobContext()
    session = FakeAnnouncingSession()
    state: dict = {}
    limit = CallLimit(0, state)
    limit.set_limit(1)
    task = asyncio.create_task(
        agent.soft_cap_announce_and_hangup(
            ctx, session, CALL_ID, 0, bridge_state=state, limit=limit
        )
    )
    await asyncio.sleep(0.5)
    assert ctx.shutdown_calls == []  # extended: not yet
    await asyncio.wait_for(task, 2)
    assert session.say_calls[0][0] == SPOKEN_LINES["en"].soft_cap
    # The phone leg is really dropped, not only the agent job.
    assert ctx.api.room.delete_room.await_count == 1
    assert ctx.shutdown_calls == [agent.SOFT_CAP_END_REASON]
    assert limit.blocked() == "ending"


async def test_hard_end_stamps_its_reason_before_the_goodbye():
    # A hang-up during the goodbye must still end as the time limit.
    ctx = FakeJobContext()
    session = FakeAnnouncingSession()
    said_before: list[int] = []
    task = asyncio.create_task(
        agent.soft_cap_announce_and_hangup(
            ctx,
            session,
            CALL_ID,
            0,
            bridge_state={},
            on_fire=lambda: said_before.append(len(session.say_calls)),
        )
    )
    await asyncio.wait_for(task, 2)
    assert said_before == [0]


def test_every_language_has_a_new_time_limit_goodbye():
    old = "let you go"
    for lines in SPOKEN_LINES.values():
        assert lines.soft_cap
        assert old not in lines.soft_cap
    assert SPOKEN_LINES["en"].soft_cap == (
        "Sorry, this call has reached its time limit and has to end now. Goodbye."
    )


async def test_soft_end_note_ends_the_request_on_a_user_turn():
    """Claude models refuse a request that ends on an assistant turn."""
    from livekit.agents.llm import ChatContext
    from livekit.agents.llm._provider_format.anthropic import to_chat_ctx

    ctx = ChatContext()
    ctx.add_message(role="system", content=["You are on a call."])
    ctx.add_message(role="user", content=["Let me process that, one second."])
    ctx.add_message(role="assistant", content=["Sure, I'll wait."])
    # What generate_reply(instructions=...) appends for the turn.
    ctx.add_message(role="system", content=[soft_end_note(100, True)])
    messages, _ = to_chat_ctx(ctx, inject_dummy_user_message=True)
    assert messages[-1]["role"] == "user"
    assert "time limit" in str(messages[-1]["content"])


def test_session_shape_used_by_pause_check():
    quiet = SimpleNamespace(user_state="listening", agent_state="listening")
    assert call_time._quiet(quiet)
    assert not call_time._quiet(
        SimpleNamespace(user_state="speaking", agent_state="listening")
    )
    assert not call_time._quiet(
        SimpleNamespace(user_state="listening", agent_state="speaking")
    )


@pytest.mark.parametrize("value", [None, 0, -5, "600", True])
def test_every_call_gets_a_limit(monkeypatch, value):
    """A call that sets no usable limit gets the deployment's, so a hold or
    a silent line always ends."""
    monkeypatch.setattr(core_settings, "hail_voice_max_duration_seconds", 420)
    assert call_time.call_limit_seconds({"max_duration_seconds": value}) == 420
    assert call_time.call_limit_seconds({}) == 420


@pytest.mark.parametrize("default", [0, -1])
def test_a_deployment_without_a_limit_still_limits_calls(monkeypatch, default):
    monkeypatch.setattr(core_settings, "hail_voice_max_duration_seconds", default)
    assert call_time.call_limit_seconds({"max_duration_seconds": 0}) == 300
    assert call_time.call_limit_seconds({"max_duration_seconds": None}) == 300
    assert DEFAULT_CALL_LIMIT_SECONDS == 300


def test_a_calls_own_limit_wins(monkeypatch):
    monkeypatch.setattr(core_settings, "hail_voice_max_duration_seconds", 300)
    assert call_time.call_limit_seconds({"max_duration_seconds": 900}) == 900


class MenuSession(QuietSession):
    """A call in a phone menu's queue. ``cut_off`` turns are interrupted by
    the next announcement, ``failed`` ones after them by a model error;
    ``on_reply`` runs in the others."""

    def __init__(
        self, *, cut_off: int = 0, failed: int = 0, on_reply=lambda: None
    ) -> None:
        super().__init__()
        self.cut_off = cut_off
        self.failed = failed
        self.on_reply = on_reply

    def generate_reply(self, *, instructions: str):
        super().generate_reply(instructions=instructions)
        interrupted = len(self.replies) <= self.cut_off
        failed = not interrupted and len(self.replies) <= self.cut_off + self.failed
        if not interrupted and not failed:
            self.on_reply()
        handle = asyncio.get_running_loop().create_future()
        handle.set_result(None)
        return _Handle(handle, interrupted, RuntimeError("model") if failed else None)


class _Handle:
    def __init__(self, done, interrupted: bool, error) -> None:
        self._done = done
        self.interrupted = interrupted
        self._error = error

    def exception(self):
        return self._error

    def __await__(self):
        return self._done.__await__()


async def _run_note(session, limit, **kwargs):
    options = {"has_extend_tool": True, "ready": lambda: True} | kwargs
    return asyncio.create_task(warn_before_end(session, limit, CALL_ID, **options))


async def _stop(task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("cut_off,failed", [(0, 0), (2, 0), (0, 2), (4, 2)])
async def test_a_queue_gets_the_note_until_a_turn_goes_through(
    monkeypatch, cut_off, failed
):
    """Nobody has answered yet, and the limit is near: the agent can add
    time. An announcement that cuts its turn off, or a failed model request,
    does not lose the note."""
    _lead(monkeypatch, 5)
    limit = CallLimit(6, {})
    session = MenuSession(
        cut_off=cut_off, failed=failed, on_reply=lambda: limit.set_limit(600)
    )
    task = await _run_note(session, limit, in_menu=lambda: True)
    try:
        await _before_the_end(limit, lambda: limit.limit_seconds == 600)
        await asyncio.sleep(0.2)
        assert len(session.replies) == cut_off + failed + 1
        assert all("no person has answered yet" in r for r in session.replies)
    finally:
        await _stop(task)


async def test_a_model_that_keeps_failing_is_not_asked_without_end(monkeypatch):
    _lead(monkeypatch, 5)
    session = MenuSession(failed=100)
    task = await _run_note(session, CallLimit(6, {}), in_menu=lambda: True)
    try:
        await asyncio.sleep(1.5)
        assert len(session.replies) == call_time.MENU_NOTE_FAILURES
    finally:
        await _stop(task)


async def test_a_person_who_answers_after_the_queue_note_gets_the_usual_one(
    monkeypatch,
):
    """The agent added no time in the menu, then a person answered."""
    _lead(monkeypatch, 5)
    menu = [True]
    session = MenuSession()
    limit = CallLimit(6, {})
    task = await _run_note(session, limit, in_menu=lambda: menu[0])
    try:
        await _before_the_end(limit, lambda: session.replies)
        await asyncio.sleep(0.2)
        assert len(session.replies) == 1  # once in the menu
        menu[0] = False
        await _before_the_end(limit, lambda: len(session.replies) == 2)
        assert "Finish the task" in session.replies[1]
    finally:
        await _stop(task)


async def test_no_queue_note_when_no_time_can_be_added(monkeypatch):
    _lead(monkeypatch, 5)
    session = MenuSession()
    task = await _run_note(
        session, CallLimit(6, {}), has_extend_tool=False, in_menu=lambda: True
    )
    try:
        await asyncio.sleep(1.3)
        assert session.replies == []
    finally:
        await _stop(task)
