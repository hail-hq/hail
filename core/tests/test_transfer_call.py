import asyncio
import uuid
from unittest.mock import AsyncMock

from hailhq.core.agent_tools import transfer_call
from hailhq.core.agent_tools.spec import BridgeOutcome, Refusal, ToolContext

CID = str(uuid.uuid4())
META = {"handover_targets": [{"contact_id": CID, "label": "Sam", "note": "Billing"}]}


RESULT_PATH = "/internal/agent/handover-result"
SMS_PATH = "/internal/agent/handover-sms"
EMAIL_PATH = "/internal/agent/handover-email"


def _post_by_path(route_reply, result_replies=None, sms_reply=None, email_reply=None):
    """``api.post`` by path: the route reply, the text and email replies, then
    ``result_replies`` in order for the result posts (then ``{"ok": True}``)."""
    results = list(result_replies or [])

    async def post(path, body):
        if path == "/internal/agent/handover":
            return route_reply
        reply = {SMS_PATH: sms_reply, EMAIL_PATH: email_reply}.get(path)
        if path == RESULT_PATH:
            reply = results.pop(0) if results else None
        if isinstance(reply, Exception):
            raise reply
        if reply is not None:
            return reply
        return {"ok": True, "sms": "sent", "email": "sent"}

    return post


def _posted(api, path):
    return [c.args[1] for c in api.post.await_args_list if c.args[0] == path]


def _all_pending() -> list:
    return [t for tasks in transfer_call._pending.values() for t in tasks]


async def _settled() -> None:
    """Wait for the background dial, text and email to finish."""
    while _all_pending():
        await asyncio.gather(*_all_pending())


def _ctx(api_reply, outcome=None):
    api = AsyncMock()
    api.post.side_effect = _post_by_path(api_reply)
    bridge = AsyncMock(return_value=outcome)
    return (
        ToolContext(
            call_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            api=api,
            hangup=None,
            send_dtmf=None,
            bridge=bridge,
            prompt=AsyncMock(),
        ),
        api,
        bridge,
    )


ROUTE = {
    "ok": True,
    "spoken": "",
    "to_e164": "+14155550120",
    "from_e164": "+14155550100",
    "trunk_id": "ST_x",
    "headers": None,
}


def test_bind_hides_without_targets() -> None:
    assert transfer_call.bind({"handover_targets": []}) is None
    assert transfer_call.bind({}) is None


def test_bind_lists_names_without_numbers() -> None:
    spec = transfer_call.bind(META)
    assert spec is not None
    assert "Sam" in spec.description and "Billing" in spec.description
    assert spec.parameters["properties"]["contact"]["enum"] == ["Sam"]
    assert spec.risk_tier == "session_control"


def test_description_tells_the_caller_they_can_stop() -> None:
    spec = transfer_call.bind(META)
    assert "still here while it rings" in spec.description
    assert "say stop" in spec.description


async def test_dial_runs_in_the_background() -> None:
    """The tool returns at once with no reply turn; the dial goes on while
    the agent keeps talking with the caller."""
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    ring = asyncio.Event()

    async def bridge(_route):
        await ring.wait()
        return BridgeOutcome("no_answer", 480, 30000)

    ctx.bridge = bridge
    assert await spec.execute(ctx, {"contact": "Sam"}) is None
    assert _posted(api, RESULT_PATH) == []
    ring.set()
    await _settled()
    assert _posted(api, RESULT_PATH)[0]["outcome"] == "no_answer"


async def test_answered() -> None:
    spec = transfer_call.bind(META)
    ctx, api, bridge = _ctx(ROUTE, BridgeOutcome("answered", None, 9000))
    said = await spec.execute(ctx, {"contact": "Sam", "reason": "an invoice"})
    assert said is None
    await _settled()
    route = bridge.await_args.args[0]
    assert route.to_e164 == "+14155550120" and route.name == "Sam"
    assert api.post.await_args_list[0].args == (
        "/internal/agent/handover",
        {"call_id": str(ctx.call_id), "contact_id": CID},
    )
    result = _posted(api, RESULT_PATH)[0]
    assert result["outcome"] == "answered" and result["ring_ms"] == 9000
    ctx.prompt.assert_not_awaited()  # the agent is muted: the two people talk


async def test_person_on_the_call_is_listed_but_never_dialed() -> None:
    """The caller is calling from the handover person's own phone: the agent
    is told so up front, and a call to the tool explains instead of
    dialing."""
    meta = {
        "handover_targets": [
            {"contact_id": CID, "label": "Sam", "note": "Billing", "on_call": True}
        ]
    }
    spec = transfer_call.bind(meta)
    line = (
        "It seems this call is already on Sam's number. Handing it over to the "
        "same number is not technically possible."
    )
    assert "already on this call" in spec.description and line in spec.description
    ctx, api, bridge = _ctx(ROUTE)
    assert await spec.execute(ctx, {"contact": "Sam", "reason": "x"}) == line
    api.post.assert_not_awaited()
    bridge.assert_not_awaited()


async def test_no_answer_has_the_agent_tell_the_caller() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE, BridgeOutcome("no_answer", 480, 30000))
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    ctx.prompt.assert_awaited_once()
    said = ctx.prompt.await_args.args[0]
    assert "Sam could not pick up" in said and "take a message" in said
    assert _posted(api, RESULT_PATH)[0]["outcome"] == "no_answer"


async def test_cancelled_dial_is_recorded_without_a_prompt() -> None:
    """cancel_transfer already gave the agent its turn."""
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE, BridgeOutcome("cancelled", None, 4000))
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    assert _posted(api, RESULT_PATH)[0]["outcome"] == "cancelled"
    ctx.prompt.assert_not_awaited()


async def test_second_transfer_while_ringing_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(transfer_call, "_RING_END_WAIT_SECONDS", 0.05)
    spec = transfer_call.bind(META)
    ctx, _, _ = _ctx(ROUTE)
    ring = asyncio.Event()

    async def bridge(_route):
        await ring.wait()
        return BridgeOutcome("no_answer", 480, 1)

    ctx.bridge = bridge
    await spec.execute(ctx, {"contact": "Sam"})
    again = await spec.execute(ctx, {"contact": "Sam"})
    assert again == (
        "Sam is still ringing. To try someone else, call cancel_transfer first."
    )
    ring.set()
    await _settled()
    # Once the first dial ended, a new one may start.
    ctx.bridge = AsyncMock(return_value=BridgeOutcome("no_answer", 480, 1))
    assert await spec.execute(ctx, {"contact": "Sam"}) is None
    await _settled()


async def test_denied_by_api() -> None:
    spec = transfer_call.bind(META)
    ctx, api, bridge = _ctx(
        {"ok": False, "spoken": "I can't connect you to that person right now."}
    )
    said = await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    assert said == "I can't connect you to that person right now."
    bridge.assert_not_awaited()
    assert api.post.await_count == 1


async def test_unknown_name() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    said = await spec.execute(ctx, {"contact": "Bob", "reason": "x"})
    assert "Sam" in said
    api.post.assert_not_awaited()


async def test_no_bridge_handle() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    ctx.bridge = None
    said = await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    assert said
    api.post.assert_not_awaited()


async def test_result_post_failure_still_connected() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE, BridgeOutcome("answered", None, 1))
    api.post.side_effect = _post_by_path(ROUTE, [RuntimeError("boom")])
    assert await spec.execute(ctx, {"contact": "Sam", "reason": "x"}) is None
    await _settled()


async def test_bridge_raises_posts_failed() -> None:
    spec = transfer_call.bind(META)
    ctx, api, bridge = _ctx(ROUTE)
    bridge.side_effect = RuntimeError("boom")
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    result = _posted(api, RESULT_PATH)[0]
    assert result["outcome"] == "failed"
    assert result["sip_status"] is None and result["ring_ms"] == 0
    ctx.prompt.assert_awaited_once()


async def test_prompt_failure_never_raises() -> None:
    spec = transfer_call.bind(META)
    ctx, _, _ = _ctx(ROUTE, BridgeOutcome("busy", 486, 1))
    ctx.prompt.side_effect = RuntimeError("session closed")
    await spec.execute(ctx, {"contact": "Sam"})
    await _settled()


def test_bind_ignores_malformed_targets() -> None:
    for bad in ([{}], [{"label": "x"}], ["not-a-dict"]):
        assert transfer_call.bind({"handover_targets": bad}) is None
    mixed = [{}, {"contact_id": CID, "label": "Sam"}, "x"]
    spec = transfer_call.bind({"handover_targets": mixed})
    assert spec.parameters["properties"]["contact"]["enum"] == ["Sam"]


async def test_reason_whitespace_collapsed() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE, BridgeOutcome("answered", None, 1))
    await spec.execute(ctx, {"contact": "Sam", "reason": " an \n  invoice "})
    await _settled()
    assert _posted(api, SMS_PATH)[0]["reason"] == "an invoice"


def test_bind_wiring() -> None:
    assert transfer_call.SPEC.bind is transfer_call.bind
    assert transfer_call.bind(META).bind is None


def _answering_bridge(order: list[str], ring_ms: int = 9000):
    """A bridge that reports the answer through ``on_answered`` and then
    mutes the agent, like the voicebot's."""

    async def bridge(route):
        post = asyncio.ensure_future(route.on_answered(ring_ms))
        order.append("muted")
        await post
        return BridgeOutcome("answered", None, ring_ms)

    return bridge


async def test_answered_posted_once() -> None:
    spec = transfer_call.bind(META)
    order: list[str] = []
    ctx, api, _ = _ctx(ROUTE)

    async def post(path, body):
        if path in (SMS_PATH, EMAIL_PATH):
            return {"sms": "sent", "email": "sent"}
        order.append(body.get("outcome") or "route")
        return ROUTE if path.endswith("/handover") else {"ok": True}

    api.post.side_effect = post
    ctx.bridge = _answering_bridge(order)
    assert await spec.execute(ctx, {"contact": "Sam", "reason": "x"}) is None
    await _settled()
    assert order == ["route", "muted", "answered"]
    [result] = _posted(api, RESULT_PATH)
    assert result["ring_ms"] == 9000 and result["contact_id"] == CID
    assert result["sms"] == "sent" and result["email"] == "sent"
    assert "picked_up_by" not in result


async def test_answered_is_posted_at_once_then_the_notices_follow() -> None:
    """The answer lifts the time limit and job shutdown waits only briefly,
    so it never waits on a slow text or email. A second post records them."""
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    base = _post_by_path(ROUTE)

    async def post(path, body):
        if path in (SMS_PATH, EMAIL_PATH):
            await asyncio.sleep(0.02)
        return await base(path, body)

    api.post.side_effect = post
    ctx.bridge = _answering_bridge([])
    await spec.execute(ctx, {"contact": "Sam"})
    await _settled()
    first, update = _posted(api, RESULT_PATH)
    assert first["outcome"] == update["outcome"] == "answered"
    assert first["sms"] == "pending" and first["email"] == "pending"
    assert update["sms"] == "sent" and update["email"] == "sent"
    assert update["tool_invocation_id"] == first["tool_invocation_id"]


async def test_caller_hears_the_no_answer_before_the_bookkeeping() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE, BridgeOutcome("busy", 486, 1000))
    order: list[str] = []
    base = _post_by_path(ROUTE)

    async def post(path, body):
        if path == RESULT_PATH:
            order.append("result")
        return await base(path, body)

    async def prompt(_text):
        order.append("prompt")

    api.post.side_effect = post
    ctx.prompt = prompt
    await spec.execute(ctx, {"contact": "Sam"})
    await _settled()
    assert order[0] == "prompt"


async def test_two_transfers_in_one_turn_dial_once(monkeypatch) -> None:
    monkeypatch.setattr(transfer_call, "_RING_END_WAIT_SECONDS", 0.05)
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    ring = asyncio.Event()
    dials: list[str] = []

    async def bridge(route):
        dials.append(route.name)
        await ring.wait()
        return BridgeOutcome("no_answer", 480, 1)

    ctx.bridge = bridge
    first, second = await asyncio.gather(
        spec.execute(ctx, {"contact": "Sam"}), spec.execute(ctx, {"contact": "Sam"})
    )
    ring.set()
    await _settled()
    assert first is None
    assert second == (
        "Sam is still ringing. To try someone else, call cancel_transfer first."
    )
    assert dials == ["Sam"]
    assert (
        len([c for c in api.post.await_args_list if c.args[0].endswith("/handover")])
        == 1
    )


async def test_ring_over_frees_the_tool_before_the_bookkeeping() -> None:
    """Once the dial returned, a new transfer may start even while the
    result post is still going."""
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE, BridgeOutcome("busy", 486, 1))
    hold = asyncio.Event()
    base = _post_by_path(ROUTE)
    asked: list = []

    async def post(path, body):
        if path == RESULT_PATH:
            await hold.wait()
        return await base(path, body)

    async def prompt(_text):
        if not asked:  # once: the second dial prompts too
            asked.append(await spec.execute(ctx, {"contact": "Sam"}))

    api.post.side_effect = post
    ctx.prompt = prompt
    await spec.execute(ctx, {"contact": "Sam"})
    while not asked:
        await asyncio.sleep(0)
    assert asked == [None]
    hold.set()
    await _settled()


def test_repeated_names_are_spoken_plainly() -> None:
    meta = {
        "handover_targets": [
            {"contact_id": CID, "label": "Sam", "note": "Billing"},
            {"contact_id": str(uuid.uuid4()), "label": "Sam (2)", "note": "Sales"},
        ]
    }
    assert transfer_call.bind(meta) is not None
    assert transfer_call._spoken("Sam (2)") == "Sam"


async def test_no_answer_names_a_repeated_person_plainly() -> None:
    meta = {"handover_targets": [{"contact_id": CID, "label": "Sam (2)", "note": "x"}]}
    spec = transfer_call.bind(meta)
    ctx, _, bridge = _ctx(ROUTE, BridgeOutcome("no_answer", 480, 1))
    await spec.execute(ctx, {"contact": "Sam (2)"})
    await _settled()
    assert ctx.prompt.await_args.args[0].startswith("Sam could not pick up")
    assert bridge.await_args.args[0].name == "Sam"


async def test_answered_post_retries(monkeypatch) -> None:
    monkeypatch.setattr(transfer_call, "_ANSWERED_BACKOFF", (0, 0))
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    api.post.side_effect = _post_by_path(
        ROUTE, [RuntimeError("a"), RuntimeError("b"), {"ok": True}]
    )
    ctx.bridge = _answering_bridge([])
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    assert len(_posted(api, RESULT_PATH)) == 3


async def test_answered_post_gives_up_after_the_last_attempt(monkeypatch) -> None:
    monkeypatch.setattr(transfer_call, "_ANSWERED_BACKOFF", (0, 0))
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    api.post.side_effect = _post_by_path(ROUTE, [RuntimeError("x")] * 5)
    ctx.bridge = _answering_bridge([])
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    assert len(_posted(api, RESULT_PATH)) == 3


def _slow_bridge(outcome):
    """A dial that takes a moment, like a real one: the text goes out first."""

    async def bridge(_route):
        await asyncio.sleep(0.01)
        return outcome

    return bridge


async def test_texts_and_emails_the_contact_while_dialing() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    ctx.bridge = _slow_bridge(BridgeOutcome("no_answer", 480, 30000))
    await spec.execute(ctx, {"contact": "Sam", "reason": " a  leak "})
    await _settled()
    [text] = _posted(api, SMS_PATH)
    [mail] = _posted(api, EMAIL_PATH)
    [result] = _posted(api, RESULT_PATH)
    assert (
        text
        == mail
        == {
            "tool_invocation_id": result["tool_invocation_id"],
            "call_id": str(ctx.call_id),
            "contact_id": CID,
            "reason": "a leak",
        }
    )
    assert result["sms"] == "sent" and result["email"] == "sent"


async def test_email_failure_never_stops_the_dial() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    api.post.side_effect = _post_by_path(ROUTE, email_reply=RuntimeError("api down"))
    ctx.bridge = _slow_bridge(BridgeOutcome("no_answer", 480, 30000))
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    result = _posted(api, RESULT_PATH)[0]
    assert result["email"] == "failed" and result["sms"] == "sent"


async def test_blocked_text_is_recorded_and_the_dial_goes_on() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    api.post.side_effect = _post_by_path(
        ROUTE, sms_reply={"sms": "blocked:us_registration"}
    )
    ctx.bridge = _slow_bridge(BridgeOutcome("no_answer", 480, 30000))
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    assert _posted(api, RESULT_PATH)[0]["sms"] == "blocked:us_registration"


async def test_text_failure_never_stops_the_dial() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    api.post.side_effect = _post_by_path(ROUTE, sms_reply=RuntimeError("api down"))
    ctx.bridge = _slow_bridge(BridgeOutcome("no_answer", 480, 30000))
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    assert _posted(api, RESULT_PATH)[0]["sms"] == "failed"
    ctx.prompt.assert_awaited_once()


async def test_slow_notice_is_pending_after_the_wait(monkeypatch) -> None:
    monkeypatch.setattr(transfer_call, "_NOTICE_WAIT_SECONDS", 0.01)
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE, BridgeOutcome("no_answer", 480, 1))
    base = _post_by_path(ROUTE)

    async def post(path, body):
        if path == SMS_PATH:
            await asyncio.sleep(0.1)
        return await base(path, body)

    api.post.side_effect = post
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    assert _posted(api, RESULT_PATH)[0]["sms"] == "pending"
    assert len(_posted(api, SMS_PATH)) == 1 and not _all_pending()


async def test_no_notice_when_the_api_refuses_the_handover() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx({"ok": False, "spoken": "no"})
    await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    await _settled()
    assert _posted(api, SMS_PATH) == [] and _posted(api, EMAIL_PATH) == []


async def test_cancelled_notice_is_reported_failed() -> None:
    task = asyncio.ensure_future(asyncio.sleep(10))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert transfer_call._notice_state(task) == "failed"


# --- cancel_transfer ----------------------------------------------------------


async def test_cancel_stops_a_ringing_dial() -> None:
    ctx, _, _ = _ctx(ROUTE)
    ctx.cancel_bridge = AsyncMock(return_value=True)
    said = await transfer_call.CANCEL_SPEC.execute(ctx, {})
    assert said.startswith("The ring is stopped.")
    ctx.cancel_bridge.assert_awaited_once()


async def test_cancel_with_nothing_ringing() -> None:
    ctx, _, _ = _ctx(ROUTE)
    ctx.cancel_bridge = AsyncMock(return_value=False)
    said = await transfer_call.CANCEL_SPEC.execute(ctx, {})
    assert said == "Nothing is ringing, so there is nothing to stop."


async def test_cancel_without_a_handle() -> None:
    ctx, _, _ = _ctx(ROUTE)
    assert await transfer_call.CANCEL_SPEC.execute(ctx, {}) == (
        "I can't connect you to anyone right now."
    )


async def test_finish_pending_waits_for_the_background_posts() -> None:
    spec = transfer_call.bind(META)
    ctx, api, _ = _ctx(ROUTE)
    ctx.bridge = _slow_bridge(BridgeOutcome("no_answer", 480, 1))
    await spec.execute(ctx, {"contact": "Sam"})
    await transfer_call.finish_pending(ctx.call_id, 1.0)
    assert _posted(api, RESULT_PATH)
    await _settled()


async def test_finish_pending_gives_up_after_the_timeout() -> None:
    blocked = asyncio.Event()
    task = transfer_call._hold("call-a", asyncio.create_task(blocked.wait()))
    await transfer_call.finish_pending("call-a", 0.01)
    assert not task.done()
    blocked.set()
    await _settled()


async def test_finish_pending_waits_only_for_its_own_call() -> None:
    other = asyncio.Event()
    task = transfer_call._hold("call-b", asyncio.create_task(other.wait()))
    await asyncio.wait_for(transfer_call.finish_pending("call-a", 5.0), timeout=1)
    assert not task.done()
    other.set()
    await _settled()


async def test_transfer_in_the_same_turn_as_a_cancel_waits_for_the_ring_to_end():
    """'Never mind, get Bob': the cancel ends the first ring a moment later,
    and the second transfer goes ahead instead of answering 'still ringing'."""
    meta = {
        "handover_targets": [
            {"contact_id": CID, "label": "Sam", "note": "x"},
            {"contact_id": str(uuid.uuid4()), "label": "Bob", "note": "y"},
        ]
    }
    spec = transfer_call.bind(meta)
    ctx, _, _ = _ctx(ROUTE)
    stop = asyncio.Event()

    async def bridge(route):
        if route.name == "Sam":
            await stop.wait()
            return BridgeOutcome("cancelled", None, 1)
        return BridgeOutcome("no_answer", 480, 1)

    ctx.bridge = bridge
    await spec.execute(ctx, {"contact": "Sam"})

    async def cancel_soon():
        await asyncio.sleep(0.05)
        stop.set()

    asyncio.ensure_future(cancel_soon())
    assert await spec.execute(ctx, {"contact": "Bob"}) is None
    await _settled()


def test_cancel_cannot_be_cut_short_or_wait_for_speech() -> None:
    assert transfer_call.CANCEL_SPEC.uninterruptible is True
    assert transfer_call.CANCEL_SPEC.waits_for_speech is False


RING_META = {
    "handover_targets": [{"contact_id": CID, "label": "Sam", "note": ""}],
    "handover_ring": {
        "key": "people",
        "ring_seconds": 40,
        "answer_check": "press_1",
        "targets": [CID],
    },
}


async def test_transfer_call_offers_snapshot_targets_not_agent_contacts() -> None:
    """A call flow's handover ring: every post names the ring's targets, so
    the API checks the person against them, not the agent's contacts. The
    dial rings for the step's seconds with its answer check."""
    spec = transfer_call.bind(RING_META)
    assert spec.parameters["properties"]["contact"]["enum"] == ["Sam"]
    ctx, api, bridge = _ctx(ROUTE, BridgeOutcome("no_answer", None, 40000))
    await spec.execute(ctx, {"contact": "Sam"})
    await _settled()
    for path in ("/internal/agent/handover", SMS_PATH, EMAIL_PATH, RESULT_PATH):
        for body in _posted(api, path):
            assert body["flow_targets"] == [CID], path
    route = bridge.await_args.args[0]
    assert route.ring_seconds == 40 and route.answer_check == "press_1"


async def test_agent_own_contacts_send_no_flow_targets() -> None:
    spec = transfer_call.bind(META)
    ctx, api, bridge = _ctx(ROUTE, BridgeOutcome("no_answer", None, 30000))
    await spec.execute(ctx, {"contact": "Sam"})
    await _settled()
    assert all("flow_targets" not in c.args[1] for c in api.post.await_args_list)
    route = bridge.await_args.args[0]
    assert route.ring_seconds is None and route.answer_check is None


async def test_in_a_sample_the_agent_only_says_it_passes_the_call() -> None:
    """The sample of a new user's setup: their own phone is on the call, so
    the agent says it passes them on and ends the call; Hail rings the
    passed call next. Nothing is dialed, texted or emailed."""
    from hailhq.core.welcome_calls import SAMPLE_STEP_META

    meta = {
        SAMPLE_STEP_META: "agent",
        "handover_targets": [
            {"contact_id": CID, "label": "Sam", "note": "Owner", "on_call": True}
        ],
    }
    spec = transfer_call.bind(meta)
    assert "already on this call" not in spec.description
    assert "Owner" in spec.description
    ctx, api, bridge = _ctx(ROUTE)
    said = await spec.execute(ctx, {"contact": "Sam", "reason": "x"})
    assert "Sam" in said and "end the call" in said
    assert "not technically possible" not in said
    api.post.assert_not_awaited()
    bridge.assert_not_awaited()
    # Another name is still refused.
    refused = await spec.execute(ctx, {"contact": "Alex", "reason": "x"})
    assert "Sam" in str(refused)
    api.post.assert_not_awaited()


async def test_from_the_browser_the_agent_never_says_it_connects() -> None:
    spec = transfer_call.bind({**META, "transport": "browser"})
    assert "no phone rings" in spec.description
    assert "Sam (Billing)" in spec.description
    assert "say nothing before" in spec.description
    assert "First tell the caller you are connecting" not in spec.description
    ctx, _, bridge = _ctx({"ok": False, "spoken": "No phone rings."})
    said = await spec.execute(ctx, {"contact": "Sam"})
    assert isinstance(said, Refusal) and '"No phone rings."' in said
    assert said.startswith("Nobody was called")
    bridge.assert_not_awaited()


async def test_from_the_browser_the_agent_passes_the_call_to_the_phone_after_it() -> (
    None
):
    """Signup: the person's phone rings right after the conversation, so the
    agent passes them on and ends it, and dials nobody itself."""
    spec = transfer_call.bind({**META, "transport": "browser", "pass_to_phone": True})
    assert "no phone rings" not in spec.description
    assert "still here while it rings" not in spec.description
    ctx, api, bridge = _ctx({"ok": False, "spoken": "No phone rings."})
    said = await spec.execute(ctx, {"contact": "Sam"})
    assert not isinstance(said, Refusal)
    assert "passing them to Sam" in said and "end the call" in said
    api.post.assert_not_awaited()
    bridge.assert_not_awaited()


def test_a_phone_call_never_passes_on_like_the_browser() -> None:
    spec = transfer_call.bind({**META, "pass_to_phone": True})
    assert "still here while it rings" in spec.description
